/**
 * A coding trace the user attaches to one attempt of the current comparison
 * (#123). The server validates the file and returns only allowlisted fields;
 * the attachment lives in this component's state, so it is gone with the
 * comparison and never changes the job or run it sits beside.
 */

import { useRef, useState } from 'react'
import { Alert, Button } from '@readysetcloud/ui'
import { api } from '../api'
import type { TraceEvent, TraceIssue, TraceValidation, TrajectoryAttempt } from '../api'

/** The server's own limit, checked here too so a huge file is never read or sent. */
export const MAX_TRACE_BYTES = 1048576
const PREVIEW_EVENTS = 100

/** The file's text; rejects when it is not UTF-8. */
function readUtf8(file: File): Promise<string> {
  return new Promise((resolve, reject) => {
    const reader = new FileReader()
    reader.onerror = () => reject(new Error('The file could not be read'))
    reader.onload = () => {
      try {
        const bytes = new Uint8Array(reader.result as ArrayBuffer)
        resolve(new TextDecoder('utf-8', { fatal: true }).decode(bytes))
      } catch {
        reject(new Error('The trace is not valid UTF-8 JSON'))
      }
    }
    reader.readAsArrayBuffer(file)
  })
}

function EventRow({ event }: { event: TraceEvent }) {
  const details = [
    event.status,
    event.timestamp,
    event.duration_ms !== undefined ? `${event.duration_ms} ms` : undefined,
    event.id !== undefined ? `id ${event.id}` : undefined
  ].filter(Boolean)
  return (
    <li className="break-all">
      <span className="font-medium">
        {[event.type, event.action].filter(Boolean).join(' · ')}
      </span>
      {[event.target, event.path].filter(Boolean).map((value, index) => (
        <span key={index} className="ml-2 font-mono text-xs">
          {value}
        </span>
      ))}
      {details.length > 0 && (
        <span className="ml-2 text-xs text-muted-foreground">{details.join(' · ')}</span>
      )}
      {event.summary && <p className="text-muted-foreground">{event.summary}</p>}
    </li>
  )
}

export default function TrajectoryTraceAttachment({
  label,
  attempt
}: {
  /** "first attempt" or "second attempt". */
  label: string
  attempt: TrajectoryAttempt
}) {
  const [attached, setAttached] = useState<{ name: string; result: TraceValidation } | null>(null)
  const [refused, setRefused] = useState<{ name: string; errors: TraceIssue[] } | null>(null)
  const [checking, setChecking] = useState(false)
  const [showAll, setShowAll] = useState(false)
  // Only the latest choice may land: a slow check must not undo a later one.
  const latest = useRef(0)

  async function attach(file: File) {
    const request = ++latest.current
    setRefused(null)
    setChecking(true)
    const refuse = (errors: TraceIssue[]) => setRefused({ name: file.name, errors })
    try {
      if (file.size > MAX_TRACE_BYTES) {
        refuse([
          { code: 'oversized', message: `The trace is larger than ${MAX_TRACE_BYTES} bytes` }
        ])
        return
      }
      const result = await api.benchmarks.validateTrace(await readUtf8(file), attempt)
      if (request !== latest.current) return
      if (result.ok) {
        setAttached({ name: file.name, result })
        setShowAll(false)
      } else {
        refuse(result.errors)
      }
    } catch (caught) {
      if (request === latest.current) {
        refuse([
          {
            code: 'check_failed',
            message: caught instanceof Error ? caught.message : String(caught)
          }
        ])
      }
    } finally {
      if (request === latest.current) setChecking(false)
    }
  }

  function remove() {
    latest.current += 1
    setAttached(null)
    setRefused(null)
    setChecking(false)
  }

  const trace = attached?.result.trace
  const events = trace?.events ?? []

  return (
    <section
      aria-label={`Coding trace, ${label}`}
      className="space-y-2 border-t border-border pt-2 text-sm"
    >
      <h3 className="font-medium">Coding trace</h3>
      <label className="flex flex-col gap-1">
        <span>
          {attached ? 'Replace' : 'Attach'} trace for the {label} (JSON, up to 1 MiB)
        </span>
        <input
          type="file"
          accept=".json,application/json"
          className="w-full text-sm"
          onChange={event => {
            const file = event.target.files?.[0]
            // Cleared so choosing the same (edited) file again is noticed.
            event.target.value = ''
            if (file) void attach(file)
          }}
        />
      </label>
      {checking && <p role="status">Checking the trace…</p>}
      {refused && (
        <Alert variant="error">
          <p>
            {refused.name} was not attached.
            {attached ? ' The earlier trace is still attached.' : ''}
          </p>
          <ul>
            {refused.errors.map((issue, index) => (
              <li key={index}>
                {issue.message}
                {issue.path ? ` (${issue.path})` : ''}
              </li>
            ))}
          </ul>
        </Alert>
      )}
      {attached && trace && (
        <div className="space-y-2">
          <p className="font-medium">User-supplied evidence</p>
          <p className="text-muted-foreground">
            From {attached.name}. Neither Nimbus nor Updraft recorded it, it is not saved, and it
            does not change this attempt or the comparison.
          </p>
          {Object.keys(trace.attempt).length === 0 && (
            <Alert variant="info">
              This trace names no identifiers, so nothing ties it to this attempt.
            </Alert>
          )}
          {attached.result.warnings.map((issue, index) => (
            <Alert key={index} variant="info">
              {issue.message}
            </Alert>
          ))}
          <p>
            {events.length} {events.length === 1 ? 'event' : 'events'}
          </p>
          <ol className="list-decimal space-y-1 pl-6">
            {(showAll ? events : events.slice(0, PREVIEW_EVENTS)).map((event, index) => (
              <EventRow key={index} event={event} />
            ))}
          </ol>
          {!showAll && events.length > PREVIEW_EVENTS && (
            <Button variant="secondary" size="sm" onClick={() => setShowAll(true)}>
              Show all {events.length} events
            </Button>
          )}
          <Button variant="secondary" size="sm" onClick={remove}>
            Remove trace
          </Button>
        </div>
      )}
    </section>
  )
}
