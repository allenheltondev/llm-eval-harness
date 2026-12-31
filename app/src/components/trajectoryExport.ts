/**
 * Filter, share and export a trajectory comparison (#126) — the browser
 * mirror of server/nimbus/agentjobs/trajectory_export.py.
 *
 * A comparison document pairs two attempts (`attempts`), the metric rows
 * that compare them (`metrics`) and the flags raised while pairing (`flags`).
 * Every function reads that document and returns a new one; the input is
 * never mutated.
 *
 * - `filterComparison` narrows both lanes by action type, file and errors
 *   (all given criteria must match) and reports the filtered count beside
 *   the full total per lane. A metric's supporting event ids are pruned to
 *   the events that survive, with `supporting_counts` keeping the filtered
 *   and full counts apart. No criteria means a reset: the full comparison
 *   comes back.
 * - `swapComparison` exchanges the two sides and recomputes each delta
 *   against the new baseline, so a swapped comparison reads exactly like
 *   one built the other way around.
 * - `shareLink` builds a link that carries only the stored attempt ids and
 *   sources. Local attachment content and names never enter the URL; their
 *   presence is reported as `requires_reattachment`. A side the viewer may
 *   not see refuses the link outright, naming the side and nothing else.
 * - `exportJson` / `exportHtml` write the comparison out redacted: tool
 *   input/output, arguments and raw payloads are dropped, and secret keys
 *   and secret-looking strings become `[redacted]`. The JSON is
 *   deterministic (sorted keys, the same spelling as Python's
 *   `json.dumps`) and round-trips; the HTML is a standalone offline
 *   document — no remote resources, no script, no `src=` — with all
 *   untrusted text escaped.
 *
 * The JSON spelling mirrors Python's `json.dumps(..., sort_keys=True)`
 * (`, ` / `: ` separators) so the UI export agrees with the CLI byte for
 * byte on JSON-native ASCII data; parity is asserted on the parsed
 * document for everything else (float spelling and non-ASCII escaping
 * differ between the two runtimes).
 */

export interface FilterCriteria {
  action_types?: unknown
  file?: unknown
  errors_only?: unknown
}

export interface ShareLinkError {
  code: string
  message: string
}

export interface ShareLinkResult {
  ok: boolean
  url: string | null
  requires_reattachment: boolean
  errors: ShareLinkError[]
}

export interface LaneCounts {
  filtered: number
  total: number
}

export interface ComparisonCounts {
  left: LaneCounts
  right: LaneCounts
}

const SIDES = ['left', 'right'] as const

/** Plain-object check mirroring Python's `isinstance(value, Mapping)`. */
export function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value)
}

/** Python truthiness: empty containers and zero are falsy, NaN is truthy. */
function pyTruthy(value: unknown): boolean {
  if (value === null || value === undefined || value === false) return false
  if (typeof value === 'number') return value !== 0
  if (typeof value === 'string') return value.length > 0
  if (Array.isArray(value)) return value.length > 0
  if (isRecord(value)) return Object.keys(value).length > 0
  return true
}

/** Python `str()`: None -> 'None', booleans capitalized. */
function pyStr(value: unknown): string {
  if (value === null || value === undefined) return 'None'
  if (typeof value === 'string') return value
  if (typeof value === 'boolean') return value ? 'True' : 'False'
  return String(value)
}

function deepCopy<T>(value: T): T {
  if (typeof structuredClone === 'function') return structuredClone(value)
  return JSON.parse(JSON.stringify(value)) as T
}

/** `posixpath.normpath`, including the exactly-two-leading-slashes rule. */
function posixNormpath(path: string): string {
  const isAbsolute = path.startsWith('/')
  const doubleSlash = path.startsWith('//') && !path.startsWith('///')
  const parts: string[] = []
  for (const part of path.split('/')) {
    if (part === '' || part === '.') continue
    if (part === '..') {
      if (parts.length > 0 && parts[parts.length - 1] !== '..') parts.pop()
      else if (!isAbsolute) parts.push('..')
      continue
    }
    parts.push(part)
  }
  const joined = parts.join('/')
  if (isAbsolute) return (doubleSlash ? '//' : '/') + joined
  return joined === '' ? '.' : joined
}

/** Path normalization shared with the server (`trajectory_metrics.normalize_path`). */
export function normalizePath(value: unknown): string | null {
  if (typeof value !== 'string' || !value.trim()) return null
  const cleaned = posixNormpath(value.trim().replace(/\\/g, '/'))
  return cleaned.startsWith('./') ? cleaned.slice(2) : cleaned
}

const TEST_RE = /\b(pytest|vitest|jest|npm test|go test|cargo test)\b/
const EDIT_KEYWORDS = ['edit', 'write', 'patch', 'str_replace', 'create_file']
const READ_KEYWORDS = ['read', 'view', 'cat', 'open_file']
const COMMAND_KEYWORDS = ['command', 'bash', 'shell', 'exec', 'run']
const FAILED_STATUSES = ['failed', 'error', 'failure']
const TYPE_KEYS = ['type', 'action', 'kind', 'name']
const PATH_KEYS = ['path', 'file', 'file_path', 'target']

/** First non-blank string of type/action/kind/name, trimmed and lowercased. */
function rawType(event: unknown): string {
  if (!isRecord(event)) return ''
  for (const key of TYPE_KEYS) {
    const value = event[key]
    if (typeof value === 'string' && value.trim()) return value.trim().toLowerCase()
  }
  return ''
}

/** Action category, mirroring the server classifier (#124). */
function category(event: unknown): string | null {
  const low = rawType(event)
  const targetValue = isRecord(event) ? event['target'] : null
  const target = (pyTruthy(targetValue) ? pyStr(targetValue) : '').toLowerCase()
  if (low === 'test' || TEST_RE.test(target)) return 'test'
  if (EDIT_KEYWORDS.some(keyword => low.includes(keyword))) return 'edit'
  if (READ_KEYWORDS.some(keyword => low.includes(keyword))) return 'read'
  if (COMMAND_KEYWORDS.some(keyword => low.includes(keyword))) return 'command'
  return low || null
}

/** Normalized paths an event touches, from the event and its `input`. */
function eventPaths(event: unknown): Set<string> {
  const paths = new Set<string>()
  if (!isRecord(event)) return paths
  const fields: Record<string, unknown>[] = [event]
  const inner = event['input']
  if (isRecord(inner)) fields.push(inner)
  for (const field of fields) {
    for (const key of PATH_KEYS) {
      const normalized = normalizePath(field[key])
      if (normalized) paths.add(normalized)
    }
  }
  return paths
}

/** Event id: `id` then `source_id`, first present. */
function eventId(event: unknown): unknown {
  if (!isRecord(event)) return null
  for (const key of ['id', 'source_id']) {
    const value = event[key]
    if (value !== null && value !== undefined) return value
  }
  return null
}

/** The event list of an attempt: `events` first, then `steps`. */
function eventList(attempt: unknown): [unknown[], string | null] {
  if (!isRecord(attempt)) return [[], null]
  for (const key of ['events', 'steps']) {
    const value = attempt[key]
    if (Array.isArray(value)) return [value, key]
  }
  return [[], null]
}

function failed(event: unknown): boolean {
  if (!isRecord(event)) return false
  const status = event['status']
  const statusText = (pyTruthy(status) ? pyStr(status) : '').toLowerCase()
  return pyTruthy(event['error']) || FAILED_STATUSES.includes(statusText)
}

function normalizeTypes(actionTypes: unknown): Set<string> {
  if (actionTypes === null || actionTypes === undefined) return new Set()
  let items: unknown[]
  if (typeof actionTypes === 'string') items = [actionTypes]
  else if (Array.isArray(actionTypes)) items = actionTypes
  else if (actionTypes instanceof Set) items = [...actionTypes]
  else return new Set()
  const out = new Set<string>()
  for (const item of items) {
    const stripped = pyStr(item).trim()
    if (stripped) out.add(stripped.toLowerCase())
  }
  return out
}

function matches(
  event: unknown,
  types: Set<string>,
  wantedFile: string | null,
  errorsOnly: boolean
): boolean {
  if (types.size === 0 && wantedFile === null && !errorsOnly) return true
  if (!isRecord(event)) return false
  if (types.size > 0 && !types.has(rawType(event))) {
    const cat = category(event)
    if (cat === null || !types.has(cat)) return false
  }
  if (wantedFile !== null && !eventPaths(event).has(wantedFile)) return false
  return !(errorsOnly && !failed(event))
}

/**
 * Filter both lanes of a comparison. All given criteria must match an
 * event for it to survive; with no criteria the full comparison comes back
 * (a reset). Adds `counts` (filtered vs total per lane) and `filters`,
 * prunes metric supporting event ids to surviving events, and adds
 * `supporting_counts` per side. The input is not mutated.
 */
export function filterComparison(
  comparison: unknown,
  criteria: FilterCriteria = {}
): Record<string, unknown> {
  const out: Record<string, unknown> = isRecord(comparison) ? deepCopy(comparison) : {}
  const types = normalizeTypes(criteria.action_types)
  const wantedFile = typeof criteria.file === 'string' ? normalizePath(criteria.file) : null
  const errorsOnly = pyTruthy(criteria.errors_only)
  const active = types.size > 0 || wantedFile !== null || errorsOnly

  const attemptsValue = out['attempts']
  const attempts: unknown[] = Array.isArray(attemptsValue) ? attemptsValue : []
  const counts: Record<string, LaneCounts> = {}
  const keptIds: Record<string, Set<string> | null> = {}
  SIDES.forEach((side, index) => {
    const attempt = index < attempts.length ? attempts[index] : null
    const [events, key] = eventList(attempt)
    const kept = events.filter(event => matches(event, types, wantedFile, errorsOnly))
    if (isRecord(attempt) && key !== null) attempt[key] = kept
    counts[side] = { filtered: kept.length, total: events.length }
    keptIds[side] =
      key !== null
        ? new Set(
            kept
              .map(event => eventId(event))
              .filter(id => id !== null && id !== undefined)
              .map(id => pyStr(id))
          )
        : null
  })
  out['counts'] = counts
  out['filters'] = {
    action_types: types.size > 0 ? [...types].sort() : null,
    file: wantedFile,
    errors_only: errorsOnly
  }

  const metricsValue = out['metrics']
  const metrics = Array.isArray(metricsValue) ? metricsValue : isRecord(metricsValue) && Array.isArray(metricsValue['rows']) ? metricsValue['rows'] : null
  if (metrics) {
    for (const row of metrics) {
      if (!isRecord(row)) continue
      const support = row['supporting_event_ids']
      if (!isRecord(support)) continue
      const supportingCounts: Record<string, LaneCounts> = {}
      for (const side of SIDES) {
        const ids = support[side]
        if (!Array.isArray(ids)) continue
        const surviving = keptIds[side]
        const pruned =
          active && surviving !== null
            ? ids.filter(id => surviving.has(pyStr(id)))
            : [...ids]
        support[side] = pruned
        supportingCounts[side] = { filtered: pruned.length, total: ids.length }
      }
      if (Object.keys(supportingCounts).length > 0) row['supporting_counts'] = supportingCounts
    }
  }
  return out
}

function isNumber(value: unknown): value is number {
  return typeof value === 'number'
}

/** Swap the `left`/`right` keys of a side-keyed mapping. */
function swapSides(value: unknown): unknown {
  if (isRecord(value) && ('left' in value || 'right' in value)) {
    const swapped: Record<string, unknown> = { ...value }
    swapped['left'] = value['right'] ?? null
    swapped['right'] = value['left'] ?? null
    return swapped
  }
  return value
}

/**
 * Swap the two sides of a comparison: attempts exchange places, metric
 * left/right values and side-keyed supporting ids, source and coverage
 * swap, and delta / delta_percent are recomputed against the new baseline
 * (percent is null on a zero baseline). The input is not mutated.
 */
export function swapComparison(comparison: unknown): Record<string, unknown> {
  const out: Record<string, unknown> = isRecord(comparison) ? deepCopy(comparison) : {}
  const attempts = out['attempts']
  if (Array.isArray(attempts)) out['attempts'] = [...attempts].reverse()
  if ('counts' in out) out['counts'] = swapSides(out['counts'])
  const metricsValue = out['metrics']
  const metrics = Array.isArray(metricsValue) ? metricsValue : isRecord(metricsValue) && Array.isArray(metricsValue['rows']) ? metricsValue['rows'] : null
  if (metrics) {
    for (const row of metrics) {
      if (!isRecord(row)) continue
      const newLeft = row['right'] ?? null
      const newRight = row['left'] ?? null
      row['left'] = newLeft
      row['right'] = newRight
      for (const key of ['supporting_event_ids', 'supporting_counts', 'source', 'coverage']) {
        if (key in row) row[key] = swapSides(row[key])
      }
      const left = row['left']
      const right = row['right']
      if (isNumber(left) && isNumber(right)) {
        row['delta'] = right - left
        row['delta_percent'] = left !== 0 ? ((right - left) / left) * 100 : null
      } else {
        row['delta'] = null
        row['delta_percent'] = null
      }
    }
  }
  return out
}

/** Stored id and source for one side, with top-level fallbacks. */
function sideRef(
  document: Record<string, unknown>,
  attempt: unknown,
  side: string
): [unknown, unknown] {
  let attemptId: unknown = null
  let source: unknown = null
  if (isRecord(attempt)) {
    const identity = attempt['identity']
    if (isRecord(identity)) attemptId = identity['attempt_id']
    if (attemptId === null || attemptId === undefined) attemptId = attempt['attempt_id']
    if (attemptId === null || attemptId === undefined) attemptId = attempt['id']
    source = attempt['source']
  }
  if (attemptId === null || attemptId === undefined) attemptId = document[`${side}_id`]
  if (source === null || source === undefined) source = document[`${side}_source`]
  return [attemptId, source]
}

function restricted(attempt: unknown): boolean {
  if (!isRecord(attempt)) return false
  const accessible = attempt['accessible']
  if (accessible === false) return true
  if (typeof accessible === 'string' && accessible.trim().toLowerCase() === 'restricted') {
    return true
  }
  return pyTruthy(attempt['restricted'])
}

/** `urllib.parse.quote_plus` with safe=''. */
function quotePlus(value: string): string {
  return encodeURIComponent(value)
    .replace(/%20/g, '+')
    .replace(/[!'()*]/g, ch => '%' + ch.charCodeAt(0).toString(16).toUpperCase())
}

/**
 * Build a share link carrying only the stored attempt ids and sources.
 * Local attachment content and names never enter the URL; their presence
 * sets `requires_reattachment`. A restricted side refuses the link with
 * `trajectory_restricted`, leaking no identity. The input is not mutated.
 */
export function shareLink(baseUrl: string, comparison: unknown): ShareLinkResult {
  const document: Record<string, unknown> = isRecord(comparison) ? comparison : {}
  const attemptsValue = document['attempts']
  const attempts: unknown[] = Array.isArray(attemptsValue) ? attemptsValue : []
  const errors: ShareLinkError[] = []
  let requiresReattachment = false
  const refs: Record<string, [unknown, unknown]> = {}
  SIDES.forEach((side, index) => {
    const attempt = index < attempts.length ? attempts[index] : null
    if (isRecord(attempt) && pyTruthy(attempt['attachment'])) requiresReattachment = true
    if (restricted(attempt)) {
      errors.push({
        code: 'trajectory_restricted',
        message: `The ${side} attempt is not available to you`
      })
      return
    }
    const [attemptId, source] = sideRef(document, attempt, side)
    if (attemptId === null || attemptId === undefined || pyStr(attemptId) === '') {
      errors.push({
        code: 'trajectory_id_required',
        message: `The ${side} attempt needs a stored id to link to`
      })
      return
    }
    if (source === null || source === undefined || pyStr(source) === '') {
      errors.push({
        code: 'trajectory_source_required',
        message: `The ${side} attempt needs a stored source to link to`
      })
      return
    }
    refs[side] = [attemptId, source]
  })
  if (errors.length > 0) {
    return { ok: false, url: null, requires_reattachment: requiresReattachment, errors }
  }
  const params: Array<[string, unknown]> = [
    ['left_id', refs['left'][0]],
    ['right_id', refs['right'][0]],
    ['left_source', refs['left'][1]],
    ['right_source', refs['right'][1]]
  ]
  const query = params.map(([key, value]) => `${quotePlus(key)}=${quotePlus(pyStr(value))}`).join('&')
  const separator = baseUrl.includes('?') ? '&' : '?'
  return {
    ok: true,
    url: `${baseUrl}${separator}${query}`,
    requires_reattachment: requiresReattachment,
    errors: []
  }
}

const DROP_KEYS = new Set(['input', 'output', 'arguments', 'args', 'raw'])
const SECRET_KEYS = new Set([
  'api_key',
  'apikey',
  'api-key',
  'api_secret',
  'apisecret',
  'authorization',
  'auth',
  'password',
  'passwd',
  'secret',
  'client_secret',
  'secret_key',
  'token',
  'access_token',
  'refresh_token',
  'id_token',
  'private_key',
  'access_key'
])
const SECRET_RE =
  /authorization\s*[:=]\s*(?:bearer\s+)?\S+|bearer\s+\S+|(?:api[_-]?key|password|secret|token)\s*[:=]\s*\S+|sk-[A-Za-z0-9_-]{4,}/gi
const REDACTED = '[redacted]'

/** Recursive redaction: drop payload keys, mask secret keys and patterns. */
function redact(value: unknown): unknown {
  if (isRecord(value)) {
    const out: Record<string, unknown> = {}
    for (const [key, item] of Object.entries(value)) {
      const lowered = key.toLowerCase()
      if (DROP_KEYS.has(lowered)) continue
      out[key] = SECRET_KEYS.has(lowered) ? REDACTED : redact(item)
    }
    return out
  }
  if (Array.isArray(value)) return value.map(redact)
  if (typeof value === 'string') return value.replace(SECRET_RE, REDACTED)
  return value
}

/**
 * Deterministic JSON with sorted keys and Python `json.dumps` separators,
 * so UI and CLI exports agree byte for byte on JSON-native ASCII data.
 */
function canonicalJson(value: unknown): string {
  if (value === null || value === undefined) return 'null'
  if (typeof value === 'string') return JSON.stringify(value)
  if (typeof value === 'number' || typeof value === 'boolean') return JSON.stringify(value)
  if (Array.isArray(value)) return `[${value.map(canonicalJson).join(', ')}]`
  if (isRecord(value)) {
    const items = Object.keys(value)
      .sort()
      .map(key => `${JSON.stringify(key)}: ${canonicalJson(value[key])}`)
    return `{${items.join(', ')}}`
  }
  return JSON.stringify(String(value))
}

/** Redacted, deterministic JSON export. The input is not mutated. */
export function exportJson(comparison: unknown): string {
  return canonicalJson(redact(comparison))
}

/** Cell text: null/undefined renders as 'unavailable'. */
function metricCell(value: unknown): string {
  return value === null || value === undefined ? 'unavailable' : text(value)
}

/** Display text mirroring the server's `_text`. */
function text(value: unknown): string {
  if (value === null || value === undefined) return ''
  if (typeof value === 'boolean') return value ? 'true' : 'false'
  if (isRecord(value) || Array.isArray(value)) return canonicalJson(value)
  return pyStr(value)
}

function escapeHtml(value: string): string {
  return value
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#x27;')
}

/**
 * Escape untrusted text for the standalone HTML export: HTML-escape, then
 * defuse remote references (`http(s)://`) and `src=` attributes with
 * numeric entities so no remote resource can load.
 */
function esc(value: unknown): string {
  return escapeHtml(text(value))
    .replace(/(https?):\/\//gi, (_match, scheme: string) => `${scheme}&#58;//`)
    .replace(/(src)=/gi, (_match, prefix: string) => `${prefix}&#61;`)
}

function capitalize(side: string): string {
  return side.charAt(0).toUpperCase() + side.slice(1).toLowerCase()
}

const STYLE = `body { font-family: system-ui, sans-serif; margin: 2rem; color: #1f2933; }
h1 { font-size: 1.35rem; }
h2 { font-size: 1.05rem; margin: 1.25rem 0 0.5rem; }
h3 { font-size: 0.95rem; margin: 0.75rem 0 0.25rem; }
table { border-collapse: collapse; margin: 0.5rem 0 1rem; }
th, td { border: 1px solid #cbd2d9; padding: 0.25rem 0.5rem; text-align: left;
       vertical-align: top; font-size: 0.875rem; }
th { background: #f5f7fa; }
.lanes { display: flex; gap: 1.5rem; flex-wrap: wrap; }
.lane { flex: 1 1 22rem; }
.muted { color: #616e7c; }
`

function flagsHtml(flags: unknown): string[] {
  const parts = ['<h2>Flags</h2>']
  if (!Array.isArray(flags) || flags.length === 0) {
    parts.push('<p class="muted">No flags.</p>')
    return parts
  }
  parts.push('<ul>')
  for (const flag of flags) {
    if (isRecord(flag)) {
      parts.push(
        `<li><strong>${esc(flag['code'])}</strong> (${esc(flag['severity'])}): ${esc(flag['message'])}</li>`
      )
    } else {
      parts.push(`<li>${esc(flag)}</li>`)
    }
  }
  parts.push('</ul>')
  return parts
}

function attemptHtml(side: string, attempt: unknown, counts: unknown): string[] {
  const parts = ['<section class="lane">', `<h2>${capitalize(side)} attempt</h2>`]
  if (isRecord(counts)) {
    parts.push(
      `<p class="muted">Showing ${esc(counts['filtered'])} of ${esc(counts['total'])} events after filtering.</p>`
    )
  }
  const rows: string[] = []
  const identity = isRecord(attempt) ? attempt['identity'] : null
  if (isRecord(identity)) {
    for (const [key, value] of Object.entries(identity)) {
      rows.push(`<tr><td>${esc(key)}</td><td>${esc(value)}</td></tr>`)
    }
  }
  if (isRecord(attempt)) {
    for (const key of ['source', 'evidence_level', 'starting_revision']) {
      if (key in attempt) rows.push(`<tr><td>${esc(key)}</td><td>${esc(attempt[key])}</td></tr>`)
    }
    const outcome = attempt['outcome']
    if (isRecord(outcome)) {
      for (const [key, value] of Object.entries(outcome)) {
        rows.push(`<tr><td>${esc(`outcome.${key}`)}</td><td>${esc(value)}</td></tr>`)
      }
    }
  }
  if (rows.length > 0) parts.push(`<table>${rows.join('')}</table>`)

  const [events, key] = eventList(attempt)
  parts.push(`<h3>${key === 'steps' ? 'Steps' : 'Events'}</h3>`)
  if (events.length === 0) {
    parts.push('<p class="muted">No events recorded.</p>')
  } else {
    parts.push('<table><tr><th>id</th><th>type</th><th>path</th><th>target</th><th>status</th><th>error</th></tr>')
    for (const event of events) {
      if (!isRecord(event)) {
        parts.push(`<tr><td colspan="6">${esc(event)}</td></tr>`)
        continue
      }
      const path =
        ['path', 'file', 'file_path']
          .map(field => event[field])
          .find(value => pyTruthy(value)) ?? null
      const cells = [eventId(event), rawType(event), path, event['target'], event['status'], event['error']]
      parts.push(`<tr>${cells.map(cell => `<td>${esc(cell)}</td>`).join('')}</tr>`)
    }
    parts.push('</table>')
  }
  parts.push('</section>')
  return parts
}

function metricsHtml(metrics: unknown): string[] {
  const parts = ['<h2>Metrics</h2>']
  if (!Array.isArray(metrics) || metrics.length === 0) {
    parts.push('<p class="muted">No metrics.</p>')
    return parts
  }
  parts.push('<table><tr><th>Metric</th><th>Left</th><th>Right</th><th>Delta</th><th>Delta %</th></tr>')
  for (const row of metrics) {
    if (!isRecord(row)) {
      parts.push(`<tr><td colspan="5">${esc(row)}</td></tr>`)
      continue
    }
    const name = text(row['metric'])
    const unit = row['unit']
    const label = unit !== null && unit !== undefined ? `${name} (${text(unit)})` : name
    parts.push(
      `<tr><td>${esc(label)}</td><td>${esc(metricCell(row['left']))}</td><td>${esc(metricCell(row['right']))}</td><td>${esc(metricCell(row['delta']))}</td><td>${esc(metricCell(row['delta_percent']))}</td></tr>`
    )
  }
  parts.push('</table>')
  return parts
}

/**
 * Standalone offline HTML export of the redacted comparison: no remote
 * resources, no script, no `src=`, untrusted text escaped. The input is
 * not mutated.
 */
export function exportHtml(comparison: unknown): string {
  const red = redact(isRecord(comparison) ? comparison : {}) as Record<string, unknown>
  const attemptsValue = red['attempts']
  const attempts: unknown[] = Array.isArray(attemptsValue) ? attemptsValue : []
  const counts = red['counts']
  const parts = [
    '<!DOCTYPE html>',
    '<html lang="en">',
    '<head>',
    '<meta charset="utf-8">',
    '<title>Trajectory comparison</title>',
    `<style>${STYLE}</style>`,
    '</head>',
    '<body>',
    '<h1>Trajectory comparison</h1>'
  ]
  parts.push(...flagsHtml(red['flags']))
  parts.push('<div class="lanes">')
  SIDES.forEach((side, index) => {
    const attempt = index < attempts.length ? attempts[index] : null
    const sideCounts = isRecord(counts) ? counts[side] : null
    parts.push(...attemptHtml(side, attempt, sideCounts))
  })
  parts.push('</div>')
  parts.push(...metricsHtml(red['metrics']))
  parts.push('</body>', '</html>', '')
  return parts.join('\n')
}

/** Validated `counts` of a filtered comparison, or null when absent. */
export function comparisonCounts(comparison: unknown): ComparisonCounts | null {
  if (!isRecord(comparison)) return null
  const counts = comparison['counts']
  if (!isRecord(counts)) return null
  const readLane = (lane: unknown): LaneCounts | null => {
    if (!isRecord(lane)) return null
    const filtered = lane['filtered']
    const total = lane['total']
    return typeof filtered === 'number' && typeof total === 'number'
      ? { filtered, total }
      : null
  }
  const left = readLane(counts['left'])
  const right = readLane(counts['right'])
  if (!left || !right) return null
  return { left, right }
}

/** Download text as a file via a temporary object-URL anchor. */
export function downloadTextFile(filename: string, content: string, mime = 'text/plain'): void {
  if (typeof document === 'undefined') return
  if (typeof URL.createObjectURL !== 'function') return
  const blob = new Blob([content], { type: `${mime};charset=utf-8` })
  const url = URL.createObjectURL(blob)
  const anchor = document.createElement('a')
  anchor.href = url
  anchor.download = filename
  document.body.appendChild(anchor)
  anchor.click()
  anchor.remove()
  URL.revokeObjectURL(url)
}
