/**
 * A trace file attached to one side of the comparison shown (#123). The server
 * checks it against the attempt and returns only display-safe fields; the
 * attachment is held here, in the browser, and never written to the run or job.
 */

import { useRef, useState } from 'react'
import type { ChangeEvent } from 'react'
import { Alert, Badge, Button } from '@readysetcloud/ui'
import { api } from '../api'
import type { TraceEvent, TraceProblem, TraceValidation, TrajectoryAttempt } from '../api'

/** The server's `MAX_TRACE_BYTES`; a larger file is not worth uploading to be refused. */
const MAX_TRACE_BYTES = 1048576
/** Events shown before asking for the rest, so a long trace does not swamp the page. */
const PREVIEW_EVENTS = 50

interface Attached {
  fileName: string
  trace: NonNullable<TraceValidation['trace']>
  warnings: TraceProblem[]
}

function EventRow({ event }: { event: TraceEvent }) {
  const details = [
    event.type && event.action ? event.action : undefined,
    event.path,
    event.target,
    event.status,
    event.duration_ms !== undefined ? `${event.duration_ms} ms` : undefined,
    event.timestamp,
    event.id !== undefined ? `id ${event.id}` : undefined
  ].filter(Boolean)
  return (
    <li className="break-words">
      <span className="font-medium">{event.type || event.action}</span>
      {details.length > 0 && (
        <span className="text-muted-foreground"> · {details.join(' · ')}</span>
      )}
      {event.summary && <p>{event.summary}</p>}
    </li>
  )
}

export default function TraceAttachment({
  side,
  attempt
}: {
  side: 'left' | 'right'
  attempt: TrajectoryAttempt
}) {
  const [attached, setAttached] = useState<Attached | null>(null)
  const [errors, setErrors] = useState<TraceProblem[]>([])
  const [checking, setChecking] = useState(false)
  const [showAll, setShowAll] = useState(false)
  // Only the latest pick counts: an earlier answer arriving late, or after Remove, is dropped.
  const latest = useRef(0)
  const name = side === 'left' ? 'first' : 'second'

  async function attach(file: File) {
    const turn = ++latest.current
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
      const { identity, starting_revision } = attempt
      const result = await api.benchmarks.validateTrace(file, {
        attempt_id: identity.attempt_id ?? undefined,
        case_id: identity.task_id ?? undefined,
        trial: identity.trial ?? undefined,
        revision: starting_revision ?? undefined
      })
      if (turn !== latest.current) return
      if (result.ok && result.trace) {
        setAttached({ fileName: file.name, trace: result.trace, warnings: result.warnings })
        setShowAll(false)
      } else {
        setErrors(result.errors)
      }
    } catch (caught) {
      if (turn !== latest.current) return
      setErrors([
        { code: 'request_failed', message: caught instanceof Error ? caught.message : String(caught) }
      ])
    }
    setChecking(false)
  }

  function pick(event: ChangeEvent<HTMLInputElement>) {
    const file = event.target.files?.[0]
    // Cleared so that picking the same file again, once corrected, is still a change.
    event.target.value = ''
    if (file) void attach(file)
  }

  function remove() {
    latest.current += 1
    setAttached(null)
    setErrors([])
    setChecking(false)
  }

  const events = attached?.trace.events ?? []
  const shown = showAll ? events : events.slice(0, PREVIEW_EVENTS)

  return (
    <section
      className="space-y-2 border-t border-border pt-2 text-sm"
      aria-label={`Trace for the ${name} attempt`}
      data-testid={`trace-${side}`}
    >
      <label className="flex flex-col gap-1">
        <span className="font-medium">
          {attached ? 'Replace trace file' : 'Attach trace file'} for the {name} attempt
        </span>
        <input
          type="file"
          accept=".json,application/json"
          className="max-w-full text-sm"
          data-testid={`trace-${side}-file`}
          onChange={pick}
        />
      </label>
      {checking && <p role="status">Checking the trace…</p>}
      {errors.length > 0 && (
        <Alert variant="error" data-testid={`trace-${side}-errors`}>
          <p>
            The file was not attached.
            {attached ? ' The previous trace is still attached.' : ''}
          </p>
          <ul>
            {errors.map((problem, index) => (
              <li key={index}>
                {problem.message}
                {problem.path ? ` (${problem.path})` : ''}
              </li>
            ))}
          </ul>
        </Alert>
      )}
      {attached && (
        <div className="space-y-2" data-testid={`trace-${side}-preview`}>
          <p className="flex flex-wrap items-center gap-2">
            <Badge>User-supplied</Badge>
            <span className="break-all font-mono text-xs">{attached.fileName}</span>
            <span>
              {events.length} {events.length === 1 ? 'event' : 'events'}
            </span>
          </p>
          <p className="text-muted-foreground">
            This evidence comes from your file. Nimbus did not record or verify it, and it does not
            change the attempt or the comparison above. It is kept on this page only, until you
            compare again or leave.
          </p>
          {Object.keys(attached.trace.attempt).length === 0 && (
            <Alert variant="info">
              The file names no job, stack, case, trial or revision, so nothing ties it to this
              attempt.
            </Alert>
          )}
          {attached.warnings.map(warning => (
            <Alert key={warning.path ?? warning.message} variant="info">
              {warning.message}
            </Alert>
          ))}
          <ol className="max-h-96 space-y-1 overflow-y-auto">
            {shown.map((event, index) => (
              <EventRow key={index} event={event} />
            ))}
          </ol>
          <div className="flex flex-wrap gap-2">
            {events.length > shown.length && (
              <Button variant="ghost" size="sm" onClick={() => setShowAll(true)}>
                Show all {events.length} events
              </Button>
            )}
            <Button variant="ghost" size="sm" data-testid={`trace-${side}-remove`} onClick={remove}>
              Remove trace
            </Button>
          </div>
        </div>
      )}
    </section>
  )
}
