/**
 * The Settings tab: this installation's settings, kept on the server (#105).
 *
 * Today that is the Updraft connection the Benchmarks tab builds and runs benchmarks
 * through: Updraft's URL (set at deploy), how the server authenticates, and its API key.
 * The key is write-only, like an MCP server's header values: it is typed once, sent, and
 * never shown again — only its first characters and when it was set are. Setting a new
 * one rotates it (revoke the old one in Updraft afterwards).
 */

import { useEffect, useState, type FormEvent } from 'react'
import {
  Alert,
  Button,
  Card,
  CardBody,
  CardHeader,
  CardTitle,
  Input,
  StatusBadge
} from '@readysetcloud/ui'
import { useNotify } from '../../components/notify'
import { useInstallationStore } from '../../stores'
import type { UpdraftSettings } from '../../api'

const AUTH_LABELS: Record<UpdraftSettings['auth'], string> = {
  api_key: 'API key',
  sigv4: 'SigV4 (deprecated)',
  none: 'Not connected'
}

const AUTH_TONES: Record<UpdraftSettings['auth'], 'success' | 'warning' | 'neutral'> = {
  api_key: 'success',
  sigv4: 'warning',
  none: 'neutral'
}

function when(iso: string): string {
  const date = new Date(iso)
  return Number.isNaN(date.getTime()) ? iso : date.toLocaleString()
}

/**
 * One Updraft API key: a URL-safe ASCII token of 16–512 characters (the server's own
 * check, `KEY_PATTERN` in nimbus/agentjobs/updraft.py). Never echoes the value.
 */
export function keyProblem(value: string): string | null {
  const key = value.trim()
  if (key === '') return 'Paste the API key Updraft showed when it was created.'
  if (/\s/.test(key)) return 'An API key has no spaces.'
  if (!/^[A-Za-z0-9_.~+/=-]+$/.test(key)) {
    return 'An API key is only letters, digits and _ . ~ + / = -'
  }
  if (key.length < 16) return 'That is too short to be an API key.'
  if (key.length > 512) return 'That is too long to be an API key.'
  return null
}

function KeyForm({ updraft }: { updraft: UpdraftSettings }) {
  const [value, setValue] = useState('')
  const [problem, setProblem] = useState<string | null>(null)
  const saving = useInstallationStore(state => state.saving)
  const saveError = useInstallationStore(state => state.saveError)
  const setUpdraftKey = useInstallationStore(state => state.setUpdraftKey)
  const notify = useNotify()
  const rotating = updraft.api_key.configured

  async function handleSubmit(event: FormEvent) {
    event.preventDefault()
    const found = keyProblem(value)
    setProblem(found)
    if (found) return
    if (await setUpdraftKey(value.trim())) {
      // Write-only: nothing keeps the key once it is sent.
      setValue('')
      notify(rotating ? 'Updraft API key rotated' : 'Updraft API key saved', {
        variant: 'success'
      })
    }
  }

  return (
    <form
      className="space-y-3"
      data-testid="updraft-key-form"
      noValidate
      onSubmit={event => void handleSubmit(event)}
    >
      <Input
        label={rotating ? 'New API key' : 'API key'}
        hint={`Create it in Updraft for this installation with the scopes ${updraft.scopes.join(', ')}. It is kept as a secret and never shown again.`}
        type="password"
        autoComplete="off"
        className="font-mono"
        value={value}
        error={problem ?? undefined}
        onChange={event => setValue(event.target.value)}
      />
      {saveError && (
        <Alert variant="error" data-testid="updraft-key-save-error">
          Could not save the key: {saveError.message}
        </Alert>
      )}
      <Button type="submit" loading={saving} loadingLabel="Saving…">
        {rotating ? 'Rotate key' : 'Save key'}
      </Button>
    </form>
  )
}

function UpdraftCard({ updraft }: { updraft: UpdraftSettings }) {
  const key = updraft.api_key
  return (
    <Card data-testid="updraft-settings">
      <CardHeader>
        <CardTitle>Updraft</CardTitle>
        <StatusBadge tone={AUTH_TONES[updraft.auth]} data-testid="updraft-auth">
          {AUTH_LABELS[updraft.auth]}
        </StatusBadge>
      </CardHeader>
      <CardBody className="space-y-3">
        <dl className="grid grid-cols-[auto_1fr] gap-x-4 gap-y-1 text-sm">
          <dt className="text-muted-foreground">URL</dt>
          <dd className="font-mono" data-testid="updraft-url">
            {updraft.url ?? 'not set — deploy the stack with UPDRAFT_URL'}
          </dd>
          <dt className="text-muted-foreground">API key</dt>
          <dd data-testid="updraft-key">
            {key.configured && key.valid === false ? (
              <span data-testid="updraft-key-invalid">
                stored, but not a valid key — it is never sent; set it again
              </span>
            ) : key.configured ? (
              <>
                <code>{key.prefix}…</code>
                {key.set_at ? ` set ${when(key.set_at)}` : ''}
                {key.source === 'environment' ? ' (from NIMBUS_UPDRAFT_API_KEY)' : ''}
              </>
            ) : (
              'not set'
            )}
          </dd>
        </dl>

        {updraft.auth === 'sigv4' && (
          <Alert variant="info" data-testid="updraft-sigv4-note">
            This stack reaches Updraft SigV4-signed through UpdraftApiId, which is deprecated and
            goes away in the next release. Set Updraft's URL and an API key to switch over.
          </Alert>
        )}
        {updraft.url && !key.configured && updraft.auth !== 'sigv4' && (
          <Alert variant="info" data-testid="updraft-key-needed">
            Benchmarks can't be built or run until this installation has an API key.
          </Alert>
        )}

        {updraft.can_set_key ? (
          <KeyForm updraft={updraft} />
        ) : (
          <p className="field-hint" data-testid="updraft-key-readonly">
            {key.source === 'environment'
              ? 'The key comes from the server’s environment (NIMBUS_UPDRAFT_API_KEY); change it there.'
              : 'This server has no secret to keep a key in: a deployed stack does, or set NIMBUS_UPDRAFT_API_KEY on a local server.'}
          </p>
        )}
      </CardBody>
    </Card>
  )
}

export default function SettingsPage() {
  const updraft = useInstallationStore(state => state.updraft)
  const loading = useInstallationStore(state => state.loading)
  const error = useInstallationStore(state => state.error)
  const loadUpdraft = useInstallationStore(state => state.loadUpdraft)
  const clearSaveError = useInstallationStore(state => state.clearSaveError)

  useEffect(() => {
    clearSaveError()
    void loadUpdraft()
  }, [loadUpdraft, clearSaveError])

  return (
    <div className="max-w-3xl space-y-4" data-testid="settings-page">
      {error ? (
        <Alert variant="error" data-testid="settings-error">
          Settings could not be read: {error.message}
        </Alert>
      ) : updraft ? (
        <UpdraftCard updraft={updraft} />
      ) : (
        loading && (
          <p className="text-sm text-muted-foreground" data-testid="settings-loading">
            Loading…
          </p>
        )
      )}
    </div>
  )
}
