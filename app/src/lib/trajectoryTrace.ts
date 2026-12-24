/**
 * Browser-side validation of a user-supplied trajectory trace (#123). Mirrors
 * server/nimbus/agentjobs/trajectory_trace.py. The file is parsed as JSON
 * data only and never executed; only allowlisted display fields are kept and
 * secret-looking text is redacted.
 */

export const TRACE_FORMAT = 'nimbus.trajectory-trace'
export const TRACE_VERSION = 1
export const MAX_TRACE_BYTES = 1_048_576
export const MAX_EVENTS = 5000
export const EVIDENCE_LABEL = 'user-supplied'

const EVENT_FIELDS = [
  'id',
  'type',
  'action',
  'target',
  'path',
  'status',
  'timestamp',
  'duration_ms',
  'summary'
] as const
const IDENTITY_FIELDS = ['job_id', 'stack', 'case_id', 'trial', 'revision'] as const

export type TraceEvent = Partial<Record<(typeof EVENT_FIELDS)[number], string | number>>

export interface TraceIssue {
  code: string
  message: string
  path?: string
}

export interface TraceAttempt {
  job_id?: string
  stack?: string
  case_id?: string
  trial?: string | number
  revision?: string
}

export interface TraceValidation {
  ok: boolean
  errors: TraceIssue[]
  warnings: TraceIssue[]
  trace: { format: string; version: number; attempt: TraceAttempt; events: TraceEvent[] } | null
  evidence_label: typeof EVIDENCE_LABEL
  event_count: number
}

const SECRETS = [
  /authorization\s*[:=]\s*bearer\s+\S+/gi,
  /\bbearer\s+[A-Za-z0-9._~+/=-]+/gi,
  /\b(?:api[_-]?key|password|passwd|secret|token)\b\s*[:=]\s*\S+/gi,
  /\bsk-[A-Za-z0-9_-]{6,}/g
]

export function redact(text: string): string {
  return SECRETS.reduce((value, pattern) => value.replace(pattern, '[redacted]'), text).slice(0, 500)
}

export function exampleTrace() {
  return {
    format: TRACE_FORMAT,
    version: TRACE_VERSION,
    attempt: {
      job_id: 'job-example',
      stack: 'example-stack',
      case_id: 'case-example',
      trial: 1,
      revision: '0000000000000000000000000000000000000000'
    },
    events: [
      {
        id: 'e1',
        type: 'read_file',
        path: 'src/app.py',
        status: 'ok',
        timestamp: '2025-01-01T12:00:00Z',
        duration_ms: 12,
        summary: 'Read the module under test'
      },
      {
        id: 'e2',
        type: 'edit_file',
        path: 'src/app.py',
        status: 'ok',
        timestamp: '2025-01-01T12:00:05Z',
        duration_ms: 40,
        summary: 'Fixed the off-by-one in pagination'
      },
      {
        id: 'e3',
        type: 'run_tests',
        target: 'tests/test_app.py',
        status: 'passed',
        timestamp: '2025-01-01T12:00:20Z',
        duration_ms: 1500,
        summary: 'Targeted tests pass'
      }
    ]
  }
}

function refuse(error: TraceIssue, warnings: TraceIssue[] = [], count = 0): TraceValidation {
  return {
    ok: false,
    errors: [error],
    warnings,
    trace: null,
    evidence_label: EVIDENCE_LABEL,
    event_count: count
  }
}

const isObject = (value: unknown): value is Record<string, unknown> =>
  typeof value === 'object' && value !== null && !Array.isArray(value)

/** Identifiers the selected attempt exposes, keyed like the trace's `attempt`. */
export function attemptIdentifiers(attempt?: TraceAttempt | null): TraceAttempt {
  return attempt ?? {}
}

export function validateTrace(
  text: string,
  options: { attempt?: TraceAttempt | null; maxBytes?: number; maxEvents?: number } = {}
): TraceValidation {
  const { maxBytes = MAX_TRACE_BYTES, maxEvents = MAX_EVENTS } = options
  if (new TextEncoder().encode(text).length > maxBytes) {
    return refuse({ code: 'oversized', message: `Trace is larger than ${maxBytes} bytes.` })
  }
  let data: unknown
  try {
    data = JSON.parse(text)
  } catch {
    return refuse({ code: 'malformed_json', message: 'Trace is not valid JSON.' })
  }
  if (!isObject(data)) {
    return refuse({ code: 'malformed_json', message: 'Trace must be a JSON object.' })
  }
  if (data.format !== TRACE_FORMAT) {
    return refuse({
      code: 'unsupported_format',
      message: `format must be ${TRACE_FORMAT}.`,
      path: 'format'
    })
  }
  if (data.version !== TRACE_VERSION) {
    return refuse({
      code: 'unsupported_version',
      message: `version must be ${TRACE_VERSION}.`,
      path: 'version'
    })
  }
  const declared = data.attempt ?? {}
  if (!isObject(declared)) {
    return refuse({ code: 'malformed_event', message: 'attempt must be an object.', path: 'attempt' })
  }
  const available = options.attempt ?? {}
  const warnings: TraceIssue[] = []
  const mismatches: TraceIssue[] = []
  for (const key of IDENTITY_FIELDS) {
    const value = declared[key]
    if (value === undefined || value === null) continue
    const known = available[key]
    if (known === undefined || known === null || known === '') {
      warnings.push({
        code: 'unverifiable_identifier',
        message: `The attempt does not record ${key}, so the trace's ${key} cannot be verified.`,
        path: `attempt.${key}`
      })
    } else if (String(value) !== String(known)) {
      mismatches.push({
        code: 'identity_mismatch',
        message: `The trace's ${key} does not match the selected attempt.`,
        path: `attempt.${key}`
      })
    }
  }
  if (mismatches.length) {
    return { ...refuse(mismatches[0], warnings), errors: mismatches }
  }
  const events = data.events
  if (!Array.isArray(events) || events.length === 0) {
    return refuse(
      { code: 'malformed_event', message: 'events must be a non-empty list.', path: 'events' },
      warnings
    )
  }
  if (events.length > maxEvents) {
    return refuse(
      { code: 'too_many_events', message: `Trace has more than ${maxEvents} events.`, path: 'events' },
      warnings,
      events.length
    )
  }
  const errors: TraceIssue[] = []
  const normalized: TraceEvent[] = []
  const seen = new Set<string>()
  events.forEach((event, index) => {
    const base = `events[${index}]`
    const bad = (message: string, field = '') =>
      errors.push({ code: 'malformed_event', message, path: field ? `${base}.${field}` : base })
    if (!isObject(event)) return bad('Event must be an object.')
    const out: TraceEvent = {}
    if (!event.type && !event.action) bad('Event needs a type.', 'type')
    for (const field of EVENT_FIELDS) {
      const value = event[field]
      if (value === undefined || value === null) continue
      if (field === 'duration_ms') {
        if (typeof value !== 'number' || !Number.isFinite(value) || value < 0) {
          bad('duration_ms must be a number >= 0.', field)
        } else out[field] = value
      } else if (typeof value !== 'string') {
        bad(`${field} must be a string.`, field)
      } else if (field === 'timestamp') {
        if (Number.isNaN(Date.parse(value)) || !/^\d{4}-\d{2}-\d{2}/.test(value)) {
          bad('timestamp must be ISO-8601.', field)
        } else out[field] = value
      } else if ((field === 'type' || field === 'action') && !value.trim()) {
        bad(`${field} must be a string.`, field)
      } else out[field] = redact(value)
    }
    if (typeof event.id === 'string') {
      if (seen.has(event.id)) bad('Duplicate event id.', 'id')
      seen.add(event.id)
    }
    normalized.push(out)
  })
  if (errors.length) {
    return { ok: false, errors, warnings, trace: null, evidence_label: EVIDENCE_LABEL, event_count: events.length }
  }
  const shown: TraceAttempt = {}
  for (const key of IDENTITY_FIELDS) {
    const value = declared[key]
    if (typeof value === 'string') (shown as Record<string, unknown>)[key] = redact(value)
    else if (typeof value === 'number') (shown as Record<string, unknown>)[key] = value
  }
  return {
    ok: true,
    errors: [],
    warnings,
    trace: { format: TRACE_FORMAT, version: TRACE_VERSION, attempt: shown, events: normalized },
    evidence_label: EVIDENCE_LABEL,
    event_count: normalized.length
  }
}
