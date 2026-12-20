/**
 * The pure parts of the AI assistant keys section (#131): which scopes a choice means, how
 * a key's scopes read in the list, and how to connect Claude Code without the key ever
 * being a command-line argument or written to Claude Code's settings.
 */

export type AccessChoice = 'all:read' | 'all:write' | 'custom'
export type AreaLevel = 'none' | 'read' | 'write'
export type SetupPlatform = 'windows' | 'unix'

/** The environment variable the connection steps keep the key in. */
export const KEY_ENV_VAR = 'NIMBUS_MCP_KEY'

/** The name Claude Code knows the server by. */
export const SERVER_NAME = 'nimbus'

/** What each tool area (nimbus/mcpserver/grant.py `AREAS`) covers. */
export const AREA_LABELS: Record<string, string> = {
  runs: 'Runs',
  evals: 'Evaluations',
  bench: 'Benchmarks (write dispatches to Updraft)',
  suites: 'Suites',
  history: 'History'
}

export const ACCESS_LABELS: Record<AccessChoice, string> = {
  'all:read': 'Read everything',
  'all:write': 'Read and change everything',
  custom: 'Choose per area'
}

export const LEVEL_LABELS: Record<AreaLevel, string> = {
  none: 'No access',
  read: 'Read only',
  write: 'Read and change'
}

/** The scopes a key is minted with. */
export function scopesFor(
  choice: AccessChoice,
  levels: Record<string, AreaLevel>,
  areas: string[]
): string[] {
  if (choice !== 'custom') return [choice]
  return areas.flatMap(area => {
    const level = levels[area] ?? 'none'
    return level === 'none' ? [] : [`${area}:${level}`]
  })
}

/** A key's scopes in a few words, for the list. */
export function describeScopes(scopes: string[], areas: string[]): string {
  const writes = areas.filter(area => scopes.includes(`${area}:write`))
  const reads = areas.filter(area => scopes.includes(`${area}:read`) && !writes.includes(area))
  if (areas.length > 0 && writes.length === areas.length) return 'Read and change everything'
  if (areas.length > 0 && reads.length === areas.length) return 'Read everything'
  const parts: string[] = []
  if (writes.length) parts.push(`read and change ${writes.join(', ')}`)
  if (reads.length) parts.push(`read ${reads.join(', ')}`)
  const text = parts.join('; ')
  return text ? text[0].toUpperCase() + text.slice(1) : 'No access'
}

const LABEL_SHAPE = /^[A-Za-z0-9 ._:/-]+$/
export const LABEL_MAX = 60

/** What is wrong with a label (the server's own rule, nimbus/mcpserver/keys.py), or `null`. */
export function labelProblem(value: string): string | null {
  const label = value.trim()
  if (label === '') return 'Name the key after where it is used, e.g. "laptop claude".'
  if (label.length > LABEL_MAX) return `A name is at most ${LABEL_MAX} characters.`
  if (!LABEL_SHAPE.test(label)) return 'A name is letters, digits, spaces and . _ : / - only.'
  return null
}

export interface SetupStep {
  title: string
  detail?: string
  command?: string
}

/**
 * The header, as Claude Code is given it: the literal text `${NIMBUS_MCP_KEY}`, in single
 * quotes that neither PowerShell nor a POSIX shell expands inside. Claude Code stores the
 * reference and fills in the key each time it connects, so the key is never a process
 * argument and never written to `~/.claude.json`.
 */
export const HEADER_WITH_ENV_REFERENCE = `'Authorization: Bearer \${${KEY_ENV_VAR}}'`

export function addServerCommand(serverUrl: string): string {
  return `claude mcp add --transport http --scope user ${SERVER_NAME} ${serverUrl} --header ${HEADER_WITH_ENV_REFERENCE}`
}

/** How to connect Claude Code on this kind of computer. */
export function setupSteps(platform: SetupPlatform, serverUrl: string): SetupStep[] {
  const add: SetupStep = {
    title: 'Add the server to Claude Code',
    detail: `Keep the single quotes: Claude Code stores \${${KEY_ENV_VAR}} by name and fills in the key each time it connects, so the key is never in the command or in its settings.`,
    command: addServerCommand(serverUrl)
  }
  const check: SetupStep = {
    title: 'Check it',
    detail: `Run "claude mcp list": ${SERVER_NAME} should show as connected.`
  }
  if (platform === 'windows') {
    return [
      {
        title: 'Save the key as a user environment variable',
        detail:
          'Run this in PowerShell and paste the key when asked: pasting at the prompt keeps it out of your command history. It is stored in your Windows user settings, readable by programs running as you.',
        command: `[Environment]::SetEnvironmentVariable('${KEY_ENV_VAR}', (Read-Host 'Paste your MCP key'), 'User')`
      },
      {
        title: 'Open a new terminal',
        detail: `Restart Claude Code (and the Claude desktop app) so it sees ${KEY_ENV_VAR}.`
      },
      add,
      check
    ]
  }
  return [
    {
      title: 'Save the key in your shell profile',
      detail: `Add this line to ~/.zshrc or ~/.bashrc with a text editor, with your key in place of the placeholder, then open a new terminal. The file holds the key, so keep it readable only by you (chmod 600).`,
      command: `export ${KEY_ENV_VAR}='nimbusmcp_…'`
    },
    add,
    check
  ]
}

export function guessPlatform(
  userAgent: string = typeof navigator === 'undefined' ? '' : navigator.userAgent
): SetupPlatform {
  return /windows/i.test(userAgent) ? 'windows' : 'unix'
}
