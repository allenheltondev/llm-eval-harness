/**
 * Browser-side check of a user-supplied coding trace (#123). Mirrors
 * server/nimbus/agentjobs/trajectory_trace.py: the file is parsed as JSON
 * data only, never executed; only allowlisted display fields are kept and
 * secret-looking strings are redacted.
 */

import type { TrajectoryAttempt } from '../api'

export const TRACE_FORMAT = 'nimbus.trajectory-trace'
export const TRACE_VERSION = 1
export const MAX_TRACE_BYTES = 1048576
export const MAX_EVENTS = 5000
export const EVIDENCE_LABEL = 'user-supplied'

export interface TraceEvent {
  id?: string
  type?: string
  action?: string
  target?: string
  path?: string
  status?: string
  timestamp?: string
  duration_ms?: number
  summary?: string
}

export interface TraceError {
  code: string
  message: string
  path?: string
}

export interface TraceAttachment {
  evidence_label: typeof EVIDENCE_LABEL
  source: 'browser_attachment'
  side: 'left' | 'right'
  fileName?: string
  trace: { format: string; version: number; attempt: Record<string, string>; events: TraceEvent[] }
  event_count: number
  warnings: TraceError[]
}

export type TraceResult =
  | { ok: true; attachment: Omit<TraceAttachment, 'side'>; errors: []; warnings: TraceError[] }
  | { ok: false; errors: TraceError[]; warnings: TraceError[] }

const IDENTITY_FIELDS = ['job_id', 'stack', 'case_id', 'trial', 'revision'] as const
const SECRET_PATTERNS = [
  /authorization\s*[:=]\s*bearer\s+[^\s"']+/gi,
  /\b(?:api[_-]?key|password|secret|token)\s*[=:]\s*[^\s"',;&]+/gi,
  /\bbearer\s+[A-Za-z0-9._~+/=-]+/gi,
  /\bsk-[A-Za-z0-9_-]+/g
]

export function redactText(text: string): string {
  return SECRET_PATTERNS.reduce((acc, re) => acc.replace(re, '[redacted]'), text).slice(0, 2000)
}

export function exampleTrace() {
  return {
    format: TRACE_FORMAT,
    version: TRACE_VERSION,
    attempt: { job_id: 'example-job-1', stack: 'example-stack', case_id: 'example-case', trial: 1 },
    events: [
      {
        id: 'e1',
        type: 'read_file',
        path: 'src/app.py',
        status: 'ok',
        timestamp: '2025-01-01T10:00:00Z',
        duration_ms: 12,
        summary: 'Read the module under test'
      },
      {
        id: 'e2',
        type: 'edit_file',
        path: 'src/app.py',
        status: 'ok',
        timestamp: '2025-01-01T10:00:05Z',
        duration_ms: 40,
        summary: 'Fixed the off-by-one error'
      },
      {
        id: 'e3',
        action: 'run_tests',
        target: 'tests/test_app.py',
        status: 'passed',
        timestamp: '2025-01-01T10:00:20Z',
        duration_ms: 2300,
        summary: 'All tests pass'
      }
    ]
  }
}

function available(attempt: TrajectoryAttempt | null | undefined): Record<string, string[]> {
  const out: Record<string, string[]> = {
    job_id: [],
    stack: [],
    case_id: [],
    trial: [],
    revision: []
  }
  if (!attempt) return out
  const id = attempt.identity
  const add = (field: string, ...values: unknown[]) => {
    for (const v of values)
      if (v !== null && v !== undefined && v !== '') out[field].push(String(v))
  }
  if (id.attempt_id) {
    const [stack, ...rest] = id.attempt_id.split('#')
    if (rest.length) add('job_id', id.attempt_id, rest.join('#'))
    else add('job_id', id.attempt_id)
    if (rest.length) add('stack', stack)
  }
  add('case_id', id.task_id)
  add('trial', id.trial)
  add('revision', attempt.starting_revision)
  return out
}

function fail(code: string, message: string, path?: string): TraceResult {
  return { ok: false, errors: [{ code, message, ...(path ? { path } : {}) }], warnings: [] }
}

export function validateTraceText(text: string, attempt?: TrajectoryAttempt | null): TraceResult {
  if (new TextEncoder().encode(text).length > MAX_TRACE_BYTES) {
    return fail('oversized', `Trace exceeds ${MAX_TRACE_BYTES} bytes`)
  }
  let data: unknown
  try {
    data = JSON.parse(text)
  } catch {
    return fail('malformed_json', 'Trace is not valid JSON')
  }
  const obj = data as Record<string, unknown> | null
  if (!obj || typeof obj !== 'object' || Array.isArray(obj) || obj.format !== TRACE_FORMAT) {
    return fail('unsupported_format', `format must be ${TRACE_FORMAT}`, 'format')
  }
  if (obj.version !== TRACE_VERSION) {
    return fail('unsupported_version', `version must be ${TRACE_VERSION}`, 'version')
  }
  const warnings: TraceError[] = []
  const safeAttempt: Record<string, string> = {}
  const declared = obj.attempt
  if (declared !== undefined && declared !== null) {
    if (typeof declared !== 'object' || Array.isArray(declared)) {
      return fail('malformed_event', 'attempt must be an object', 'attempt')
    }
    const avail = available(attempt)
    for (const field of IDENTITY_FIELDS) {
      const value = (declared as Record<string, unknown>)[field]
      if (value === undefined || value === null || typeof value === 'object') continue
      if (avail[field].length === 0) {
        warnings.push({
          code: 'unverifiable_identifier',
          message: `${field} cannot be verified: the attempt has no ${field} recorded`,
          path: `attempt.${field}`
        })
      } else if (!avail[field].includes(String(value))) {
        return fail('identity_mismatch', `${field} does not match the attempt`, `attempt.${field}`)
      }
      safeAttempt[field] = redactText(String(value))
    }
  }
  const events = obj.events
  if (!Array.isArray(events) || events.length === 0) {
    return fail('malformed_event', 'events must be a non-empty list', 'events')
  }
  if (events.length > MAX_EVENTS) {
    return fail('too_many_events', `Trace has more than ${MAX_EVENTS} events`, 'events')
  }
  const seen = new Set<string>()
  const out: TraceEvent[] = []
  for (let i = 0; i < events.length; i++) {
    const raw = events[i] as Record<string, unknown> | null
    const path = `events[${i}]`
    if (!raw || typeof raw !== 'object' || Array.isArray(raw)) {
      return fail('malformed_event', 'event must be an object', path)
    }
    const kind = raw.type ?? raw.action
    if (typeof kind !== 'string' || !kind.trim()) {
      return fail('malformed_event', 'event needs a type or action', path)
    }
    const event: TraceEvent = {}
    for (const field of [
      'id',
      'type',
      'action',
      'target',
      'path',
      'status',
      'timestamp',
      'duration_ms',
      'summary'
    ] as const) {
      const value = raw[field]
      if (value === undefined || value === null) continue
      if (field === 'duration_ms') {
        if (typeof value !== 'number' || !Number.isFinite(value) || value < 0) {
          return fail('malformed_event', 'duration_ms must be a number >= 0', `${path}.duration_ms`)
        }
        event.duration_ms = value
      } else if (field === 'timestamp') {
        if (
          typeof value !== 'string' ||
          !/^\d{4}-\d{2}-\d{2}([T ]\d{2}:\d{2}(:\d{2}(\.\d+)?)?(Z|[+-]\d{2}:?\d{2})?)?$/i.test(
            value
          ) ||
          Number.isNaN(Date.parse(value))
        ) {
          return fail('malformed_event', 'timestamp must be ISO-8601', `${path}.timestamp`)
        }
        event.timestamp = value
      } else {
        if (typeof value !== 'string' && typeof value !== 'number') {
          return fail('malformed_event', `${field} must be a string`, `${path}.${field}`)
        }
        ;(event as Record<string, string>)[field] = redactText(String(value))
      }
    }
    if (event.id !== undefined) {
      if (seen.has(event.id)) return fail('malformed_event', 'duplicate event id', `${path}.id`)
      seen.add(event.id)
    }
    out.push(event)
  }
  return {
    ok: true,
    errors: [],
    warnings,
    attachment: {
      evidence_label: EVIDENCE_LABEL,
      source: 'browser_attachment',
      trace: { format: TRACE_FORMAT, version: TRACE_VERSION, attempt: safeAttempt, events: out },
      event_count: out.length,
      warnings
    }
  }
}
