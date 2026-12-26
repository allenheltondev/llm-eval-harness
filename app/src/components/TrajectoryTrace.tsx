/**
 * A user's own coding trace for one compared attempt (#123): attach, preview,
 * replace or remove. The server checks the file and returns only what may be
 * shown; the attachment lives here, in the browser, and changes nothing about
 * the job or the comparison. Everything from the file is rendered as text.
 */

import { useRef, useState } from 'react'
import { Alert, Button } from '@readysetcloud/ui'
import { api } from '../api'
import type {
  TrajectoryAttempt,
  TrajectoryTraceAttachment,
  TrajectoryTraceEvent,
  TrajectoryTraceIssue
} from '../api'

/** Mirrors `MAX_TRACE_BYTES` in the server, so a huge file is never uploaded. */
export const MAX_TRACE_BYTES = 1048576
const PAGE_SIZE = 100

const sideName = { left: 'first', right: 'second' } as const

function message(caught: unknown): string {
  return caught instanceof Error ? caught.message : String(caught)
}

export function ExampleTraceDownload() {
  const [error, setError] = useState<string | null>(null)

  async function download() {
    setError(null)
    try {
      const trace = await api.benchmarks.exampleTrajectoryTrace()
      const blob = new Blob([`${JSON.stringify(trace, null, 2)}\n`], { type: 'application/json' })
      const url = URL.createObjectURL(blob)
      const anchor = document.createElement('a')
      anchor.href = url
      anchor.download = 'trajectory-trace-example.json'
      document.body.appendChild(anchor)
      anchor.click()
      anchor.remove()
      URL.revokeObjectURL(url)
    } catch (caught) {
      setError(message(caught))
    }
  }

  return (
    <div className="space-y-2">
      <p className="text-sm text-muted-foreground">
        After comparing, you can attach your own JSON coding trace to either attempt. The
        example&apos;s identifiers are made up: replace them with the attempt&apos;s, or remove them.{' '}
        <button
          type="button"
          className="underline"
          data-testid="trajectory-example-btn"
          onClick={() => void download()}
        >
          Download example trace
        </button>
      </p>
      {error && (
        <Alert variant="error" data-testid="trajectory-example-error">
          {error}
        </Alert>
      )}
    </div>
  )
}

function EventRow({ event }: { event: TrajectoryTraceEvent }) {
  const details = [
    event.status,
    event.timestamp,
    event.duration_ms === undefined ? undefined : `${event.duration_ms} ms`,
    event.id === undefined ? undefined : `id ${event.id}`
  ].filter(Boolean)
  return (
    <li className="break-words">
      <span className="font-medium">{[event.type, event.action].filter(Boolean).join(' · ')}</span>
      {[event.path, event.target].filter(Boolean).map((value, index) => (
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

export default function TrajectoryTrace({
  side,
  attempt
}: {
  side: 'left' | 'right'
  attempt: TrajectoryAttempt
}) {
  const [attachment, setAttachment] = useState<TrajectoryTraceAttachment | null>(null)
  const [fileName, setFileName] = useState('')
  const [errors, setErrors] = useState<TrajectoryTraceIssue[]>([])
  const [checking, setChecking] = useState(false)
  const [shown, setShown] = useState(PAGE_SIZE)
  // Only the latest pick (or removal) may change what is attached.
  const latest = useRef(0)

  async function attach(file: File) {
    const ticket = ++latest.current
    setErrors([])
    if (file.size > MAX_TRACE_BYTES) {
      setChecking(false)
      setErrors([
        { code: 'oversized', message: `The trace is larger than ${MAX_TRACE_BYTES} bytes` }
      ])
      return
    }
    setChecking(true)
    try {
      const result = await api.benchmarks.checkTrajectoryTrace(file, {
        side,
        attempt_id: attempt.identity.attempt_id,
        task_id: attempt.identity.task_id,
        trial: attempt.identity.trial,
        starting_revision: attempt.starting_revision
      })
      if (ticket !== latest.current) return
      if (result.ok && result.attachment) {
        setAttachment(result.attachment)
        setFileName(file.name)
        setShown(PAGE_SIZE)
      } else {
        setErrors(result.errors)
      }
    } catch (caught) {
      if (ticket !== latest.current) return
      setErrors([{ code: 'request_failed', message: message(caught) }])
    }
    setChecking(false)
  }

  function remove() {
    latest.current += 1
    setAttachment(null)
    setErrors([])
    setChecking(false)
  }

  const events = attachment?.trace.events ?? []
  return (
    <section
      className="space-y-2 rounded border border-border p-3 text-sm"
      aria-label={`Trace for the ${sideName[side]} attempt`}
      data-testid={`trajectory-${side}-trace`}
    >
      <label className="flex flex-col gap-1">
        <span className="font-medium">
          {attachment ? 'Replace trace' : 'Attach trace'} ({sideName[side]} attempt)
        </span>
        <input
          type="file"
          accept=".json,application/json"
          className="w-full text-sm"
          data-testid={`trajectory-${side}-trace-file`}
          onChange={event => {
            const file = event.target.files?.[0]
            // Cleared so that picking the same, now corrected, file checks it again.
            event.target.value = ''
            if (file) void attach(file)
          }}
        />
      </label>
      {checking && <p role="status">Checking trace…</p>}
      {errors.length > 0 && (
        <Alert variant="error" data-testid={`trajectory-${side}-trace-error`}>
          {errors.map(error => (
            <p key={error.code + error.path}>
              {error.message}
              {error.path ? ` (${error.path})` : ''}
            </p>
          ))}
          {attachment && <p>The previously attached trace is unchanged.</p>}
        </Alert>
      )}
      {attachment && (
        <div className="space-y-2" data-testid={`trajectory-${side}-trace-preview`}>
          <p>
            <strong>User-supplied evidence.</strong> Not recorded by the job or verified by Nimbus,
            not saved, and not part of the paired conclusion.
          </p>
          <p className="break-words text-muted-foreground">
            {fileName} · {attachment.event_count} {attachment.event_count === 1 ? 'event' : 'events'}
          </p>
          {attachment.warnings.map(warning => (
            <Alert key={warning.code + warning.path} variant="info">
              {warning.message}
            </Alert>
          ))}
          <ol className="max-h-96 list-inside list-decimal space-y-1 overflow-y-auto">
            {events.slice(0, shown).map((event, index) => (
              <EventRow key={index} event={event} />
            ))}
          </ol>
          <div className="flex flex-wrap gap-2">
            {events.length > shown && (
              <Button
                variant="secondary"
                size="sm"
                data-testid={`trajectory-${side}-trace-more`}
                onClick={() => setShown(count => count + PAGE_SIZE)}
              >
                Show more events ({events.length - shown} left)
              </Button>
            )}
            <Button
              variant="secondary"
              size="sm"
              data-testid={`trajectory-${side}-trace-remove`}
              onClick={remove}
            >
              Remove trace
            </Button>
          </div>
        </div>
      )}
    </section>
  )
}
