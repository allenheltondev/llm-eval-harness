/**
 * AI assistant keys (#131): personal keys Claude Code or any MCP client presents to this
 * stack's MCP server, on the Settings tab.
 *
 * Lists every key (whose, what it may do, when it expires and was last used; never the
 * key), mints one for the signed-in user, and revokes any. A new key is shown once, with
 * a copy button and the steps to connect Claude Code that keep it in `NIMBUS_MCP_KEY`
 * rather than on a command line or in Claude Code's settings. The server's address is
 * shown above it all, in every state, with a copy button. Minting needs a sign-in in
 * the last 15 minutes; past that the section offers to sign in again. Locally (sign-in
 * off) there are no keys: the MCP server is open on localhost, and the section says so.
 */

import { useEffect, useRef, useState, type FormEvent } from 'react'
import {
  Alert,
  Badge,
  Button,
  Card,
  CardBody,
  CardHeader,
  CardTitle,
  Input,
  SegmentedControl,
  Select
} from '@readysetcloud/ui'
import { useNotify } from '../../components/notify'
import { useSession } from '../../auth'
import { mcpServerUrl, type McpKey, type McpKeyList } from '../../api'
import { useMcpKeyStore } from '../../stores'
import {
  ACCESS_LABELS,
  AREA_LABELS,
  KEY_ENV_VAR,
  LEVEL_LABELS,
  LABEL_MAX,
  SERVER_NAME,
  describeScopes,
  guessPlatform,
  labelProblem,
  scopesFor,
  setupSteps,
  type AccessChoice,
  type AreaLevel,
  type SetupPlatform
} from './mcpSetup'

const LIFETIMES = [30, 90, 180, 365]

function when(iso: string | null): string {
  if (!iso) return 'never'
  const date = new Date(iso)
  return Number.isNaN(date.getTime()) ? iso : date.toLocaleString()
}

function CodeBlock({ children, label }: { children: string; label?: string }) {
  return (
    <pre
      className="overflow-x-auto rounded-md bg-muted px-3 py-2 font-mono text-xs text-foreground"
      aria-label={label}
    >
      <code>{children}</code>
    </pre>
  )
}

export function SetupInstructions({ serverUrl }: { serverUrl: string }) {
  const [platform, setPlatform] = useState<SetupPlatform>(() => guessPlatform())
  return (
    <div className="space-y-3" data-testid="mcp-key-setup">
      <SegmentedControl<SetupPlatform>
        aria-label="Your computer"
        value={platform}
        onChange={setPlatform}
        options={[
          { value: 'unix', label: 'macOS or Linux' },
          { value: 'windows', label: 'Windows' }
        ]}
      />
      <ol className="list-decimal space-y-3 pl-5 text-sm">
        {setupSteps(platform, serverUrl).map(step => (
          <li key={step.title} className="space-y-1">
            <strong className="text-foreground">{step.title}</strong>
            {step.detail && <p className="text-muted-foreground">{step.detail}</p>}
            {step.command && <CodeBlock>{step.command}</CodeBlock>}
          </li>
        ))}
      </ol>
      <p className="field-hint">
        Server address <code className="font-mono">{serverUrl}</code>. Any MCP client that can send
        an <code className="font-mono">Authorization: Bearer &lt;key&gt;</code> header connects the
        same way.
      </p>
    </div>
  )
}

/**
 * Where to connect, shown in every state of the section: before any key exists, locally,
 * and when keys cannot be read. A key is no use without it.
 */
export function ServerAddress({ serverUrl }: { serverUrl: string }) {
  const notify = useNotify()

  function copy() {
    if (!navigator.clipboard) {
      notify('Copy is not available here: select the address and copy it', { variant: 'error' })
      return
    }
    navigator.clipboard.writeText(serverUrl).then(
      () => notify('Server address copied', { variant: 'success' }),
      () => notify('Could not copy: select the address and copy it', { variant: 'error' })
    )
  }

  return (
    <div className="space-y-2" data-testid="mcp-server-address">
      <h3 className="text-sm font-semibold text-foreground">MCP server address</h3>
      <div className="flex items-start gap-2">
        <div className="min-w-0 flex-1">
          <CodeBlock label="MCP server address">{serverUrl}</CodeBlock>
        </div>
        <Button size="sm" variant="secondary" onClick={copy}>
          Copy
        </Button>
      </div>
      <p className="field-hint">
        Streamable HTTP (in Claude Code, <code className="font-mono">--transport http</code>). Send
        the key as <code className="font-mono">Authorization: Bearer &lt;key&gt;</code>; the server
        does not use OAuth.
      </p>
    </div>
  )
}

function MintedKey({ serverUrl }: { serverUrl: string }) {
  const minted = useMcpKeyStore(state => state.minted)
  const dismiss = useMcpKeyStore(state => state.dismissMinted)
  const notify = useNotify()
  const heading = useRef<HTMLHeadingElement>(null)

  useEffect(() => {
    heading.current?.focus()
  }, [minted])

  if (!minted) return null

  function copy() {
    if (!navigator.clipboard) {
      notify('Copy is not available here: select the key and copy it', { variant: 'error' })
      return
    }
    navigator.clipboard.writeText(minted!.key).then(
      () => notify('Key copied', { variant: 'success' }),
      () => notify('Could not copy: select the key and copy it', { variant: 'error' })
    )
  }

  return (
    <div className="space-y-3 rounded-md border border-border p-3" data-testid="mcp-key-minted">
      <div role="status" className="space-y-2">
        <h3 ref={heading} tabIndex={-1} className="text-sm font-semibold text-foreground">
          Copy your new key now
        </h3>
        <p className="text-sm text-muted-foreground">
          This is the only time “{minted.info.label}” is shown. If you lose it, revoke it and create
          another.
        </p>
        <CodeBlock label="New MCP key">{minted.key}</CodeBlock>
        <div className="flex gap-2">
          <Button size="sm" onClick={copy}>
            Copy key
          </Button>
          <Button size="sm" variant="ghost" onClick={dismiss}>
            Done
          </Button>
        </div>
      </div>
      <h4 className="text-sm font-semibold text-foreground">Connect Claude Code</h4>
      <SetupInstructions serverUrl={serverUrl} />
    </div>
  )
}

function CreateForm({ list }: { list: McpKeyList }) {
  const [label, setLabel] = useState('')
  const [problem, setProblem] = useState<string | null>(null)
  const [choice, setChoice] = useState<AccessChoice>('all:read')
  const [levels, setLevels] = useState<Record<string, AreaLevel>>({})
  const [days, setDays] = useState(String(list.default_days))
  const creating = useMcpKeyStore(state => state.creating)
  const createError = useMcpKeyStore(state => state.createError)
  const create = useMcpKeyStore(state => state.create)
  const lifetimes = LIFETIMES.filter(n => n <= list.max_days)
  const scopes = scopesFor(choice, levels, list.areas)

  async function handleSubmit(event: FormEvent) {
    event.preventDefault()
    const found =
      labelProblem(label) ??
      (scopes.length === 0 ? 'Give the key access to at least one area.' : null)
    setProblem(found)
    if (found) return
    if (await create({ label: label.trim(), scopes, days: Number(days) })) setLabel('')
  }

  return (
    <form
      className="space-y-3"
      data-testid="mcp-key-form"
      noValidate
      onSubmit={event => void handleSubmit(event)}
    >
      <Input
        label="Name"
        hint="Where the key is used, e.g. laptop claude."
        value={label}
        maxLength={LABEL_MAX}
        autoComplete="off"
        error={problem ?? undefined}
        onChange={event => setLabel(event.target.value)}
      />
      <Select
        label="Access"
        hint="A key acts as you: what it does is done in your name."
        value={choice}
        onChange={event => setChoice(event.target.value as AccessChoice)}
      >
        {(Object.keys(ACCESS_LABELS) as AccessChoice[]).map(value => (
          <option key={value} value={value}>
            {ACCESS_LABELS[value]}
          </option>
        ))}
      </Select>
      {choice === 'custom' && (
        <fieldset className="grid gap-3 sm:grid-cols-2" data-testid="mcp-key-areas">
          <legend className="sr-only">Access per area</legend>
          {list.areas.map(area => (
            <Select
              key={area}
              label={AREA_LABELS[area] ?? area}
              value={levels[area] ?? 'none'}
              onChange={event =>
                setLevels(current => ({ ...current, [area]: event.target.value as AreaLevel }))
              }
            >
              {(Object.keys(LEVEL_LABELS) as AreaLevel[]).map(value => (
                <option key={value} value={value}>
                  {LEVEL_LABELS[value]}
                </option>
              ))}
            </Select>
          ))}
        </fieldset>
      )}
      <Select label="Expires after" value={days} onChange={event => setDays(event.target.value)}>
        {lifetimes.map(n => (
          <option key={n} value={String(n)}>
            {n} days
          </option>
        ))}
      </Select>
      {createError && (
        <Alert variant="error" data-testid="mcp-key-create-error">
          Could not create the key: {createError.message}
        </Alert>
      )}
      <Button type="submit" loading={creating} loadingLabel="Creating…">
        Create key
      </Button>
    </form>
  )
}

function KeyRow({ item, areas }: { item: McpKey; areas: string[] }) {
  const [confirming, setConfirming] = useState(false)
  const revoking = useMcpKeyStore(state => state.revoking[item.id] ?? false)
  const revoke = useMcpKeyStore(state => state.revoke)
  const notify = useNotify()

  async function handleRevoke() {
    if (await revoke(item.id)) notify(`Revoked ${item.label}`, { variant: 'success' })
    else setConfirming(false)
  }

  return (
    <li
      className="flex flex-wrap items-start justify-between gap-2 border-b border-border py-3 last:border-0"
      data-testid={`mcp-key-${item.id}`}
    >
      <div className="min-w-0 space-y-1 text-sm">
        <div className="flex flex-wrap items-center gap-2">
          <span className="font-medium text-foreground">{item.label}</span>
          {item.expired && <Badge variant="warning">Expired</Badge>}
        </div>
        <div className="text-muted-foreground">
          {item.mine ? 'Yours' : (item.owner_email ?? 'Another user')} ·{' '}
          {describeScopes(item.scopes, areas)}
        </div>
        <div className="text-xs text-muted-foreground">
          Created {when(item.created_at)} · {item.expired ? 'Expired' : 'Expires'}{' '}
          {when(item.expires_at)} · Last used {when(item.last_used_at)}
        </div>
      </div>
      {confirming ? (
        <div className="flex items-center gap-2">
          <span className="text-xs text-muted-foreground">
            Revoke {item.label}?{item.mine ? '' : ` It is ${item.owner_email ?? 'someone else'}’s.`}{' '}
            Anything using it stops at once.
          </span>
          <Button variant="error" size="sm" loading={revoking} onClick={() => void handleRevoke()}>
            Confirm
          </Button>
          <Button
            variant="ghost"
            size="sm"
            disabled={revoking}
            onClick={() => setConfirming(false)}
          >
            Cancel
          </Button>
        </div>
      ) : (
        <Button
          variant="ghost"
          size="sm"
          aria-label={`Revoke ${item.label}`}
          onClick={() => setConfirming(true)}
        >
          {item.expired ? 'Remove' : 'Revoke'}
        </Button>
      )}
    </li>
  )
}

function KeyManager({ list, serverUrl }: { list: McpKeyList; serverUrl: string }) {
  const session = useSession()
  const reauthRequired = useMcpKeyStore(state => state.reauthRequired)
  const revokeError = useMcpKeyStore(state => state.revokeError)
  const liveMine = list.keys.filter(key => key.mine && !key.expired).length
  const atLimit = liveMine >= list.max_live_keys

  return (
    <div className="space-y-4">
      <MintedKey serverUrl={serverUrl} />

      <section className="space-y-3" aria-labelledby="mcp-key-create-heading">
        <h3 id="mcp-key-create-heading" className="text-sm font-semibold text-foreground">
          Create a key
        </h3>
        {reauthRequired ? (
          <Alert variant="info" data-testid="mcp-key-reauth">
            <p>For your security, keys can only be created within 15 minutes of signing in.</p>
            <Button size="sm" className="mt-2" onClick={() => void session.signOut()}>
              Sign in again
            </Button>
          </Alert>
        ) : atLimit ? (
          <Alert variant="info" data-testid="mcp-key-limit">
            You hold {list.max_live_keys} live keys, the most one person may. Revoke one you no
            longer use to create another.
          </Alert>
        ) : (
          <CreateForm list={list} />
        )}
      </section>

      <section className="space-y-2" aria-labelledby="mcp-key-list-heading">
        <h3 id="mcp-key-list-heading" className="text-sm font-semibold text-foreground">
          Keys
        </h3>
        {revokeError && (
          <Alert variant="error" data-testid="mcp-key-revoke-error">
            Could not revoke the key: {revokeError.message}
          </Alert>
        )}
        {list.keys.length === 0 ? (
          <p className="text-sm text-muted-foreground" data-testid="mcp-keys-empty">
            No keys yet. Create one above to connect an AI assistant.
          </p>
        ) : (
          <ul aria-label="MCP keys" data-testid="mcp-keys-list">
            {list.keys.map(item => (
              <KeyRow key={item.id} item={item} areas={list.areas} />
            ))}
          </ul>
        )}
      </section>
    </div>
  )
}

function LocalExplanation({ serverUrl, reason }: { serverUrl: string; reason?: string }) {
  return (
    <div className="space-y-2" data-testid="mcp-keys-local">
      <Alert variant="info">
        {reason ??
          'AI assistant keys are for a deployed stack. Sign-in is off here, so the MCP server is open on localhost with every scope.'}
      </Alert>
      <p className="text-sm text-muted-foreground">Connect Claude Code without a key:</p>
      <CodeBlock>{`claude mcp add --transport http ${SERVER_NAME} ${serverUrl}`}</CodeBlock>
    </div>
  )
}

export default function McpKeysSection() {
  const session = useSession()
  const list = useMcpKeyStore(state => state.list)
  const loading = useMcpKeyStore(state => state.loading)
  const error = useMcpKeyStore(state => state.error)
  const unavailable = useMcpKeyStore(state => state.unavailable)
  const load = useMcpKeyStore(state => state.load)
  const dismissMinted = useMcpKeyStore(state => state.dismissMinted)
  const serverUrl = mcpServerUrl()

  useEffect(() => {
    if (session.required) void load()
    // A minted key is shown once: leaving the page forgets it.
    return () => dismissMinted()
  }, [session.required, load, dismissMinted])

  let body
  if (!session.required) {
    body = <LocalExplanation serverUrl={serverUrl} />
  } else if (unavailable) {
    body = <LocalExplanation serverUrl={serverUrl} reason={unavailable} />
  } else if (error) {
    body = (
      <Alert variant="error" data-testid="mcp-keys-error">
        <p>Keys could not be read: {error.message}</p>
        <Button size="sm" variant="secondary" className="mt-2" onClick={() => void load()}>
          Try again
        </Button>
      </Alert>
    )
  } else if (list) {
    body = <KeyManager list={list} serverUrl={serverUrl} />
  } else {
    body = loading && (
      <p className="text-sm text-muted-foreground" data-testid="mcp-keys-loading">
        Loading keys…
      </p>
    )
  }

  return (
    <Card data-testid="mcp-keys">
      <CardHeader>
        <CardTitle>AI assistant keys</CardTitle>
      </CardHeader>
      <CardBody className="space-y-3">
        <p className="text-sm text-muted-foreground">
          Let Claude Code or another AI assistant operate Nimbus through its MCP server: check runs,
          read results, and dispatch benchmarks. A key acts as you, with the access you give it,
          until it expires or is revoked; it stops working if you lose access to this stack. Keep it
          in <code className="font-mono">{KEY_ENV_VAR}</code>, never in a command or a file you
          share.
        </p>
        <ServerAddress serverUrl={serverUrl} />
        {body}
      </CardBody>
    </Card>
  )
}
