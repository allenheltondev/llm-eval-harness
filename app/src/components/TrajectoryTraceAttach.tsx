import { useState } from 'react'
import type { TrajectoryAttachment } from '../api'

/** The server's limit (`trajectory_trace.MAX_TRACE_BYTES`), checked before reading. */
const MAX_TRACE_BYTES = 1_048_576

export interface AttachedTrace {
  name: string
  text: string
}

function readText(file: File): Promise<string> {
  return new Promise((resolve, reject) => {
    const reader = new FileReader()
    reader.onload = () => resolve(String(reader.result))
    reader.onerror = () => reject(reader.error)
    reader.readAsText(file)
  })
}

/**
 * Attach a detailed coding trace from the browser (#123). The file is held for
 * the current comparison only and is always labelled user-supplied evidence.
 * The server validates it, omits raw arguments, outputs and secrets, and never
 * executes or stores its content.
 */
export default function TrajectoryTraceAttach({
  side,
  trace,
  report,
  onAttach,
  onRemove
}: {
  side: 'left' | 'right'
  trace: AttachedTrace | null
  report: TrajectoryAttachment | null
  onAttach: (trace: AttachedTrace) => void
  onRemove: () => void
}) {
  const [problem, setProblem] = useState<string | null>(null)

  async function onFile(input: HTMLInputElement) {
    const file = input.files?.[0]
    // Cleared so that choosing the same file again, once fixed, is a change.
    input.value = ''
    if (!file) return
    if (!file.name.endsWith('.json')) {
      setProblem('Choose a .json trace file.')
      return
    }
    if (file.size > MAX_TRACE_BYTES) {
      setProblem('The trace file is larger than 1 MiB.')
      return
    }
    setProblem(null)
    try {
      onAttach({ name: file.name, text: await readText(file) })
    } catch {
      setProblem('The file could not be read.')
    }
  }

  return (
    <section
      aria-label={`Attach trace to ${side} attempt`}
      className="space-y-2 text-sm"
      data-testid={`trajectory-${side}-trace`}
    >
      <h3 className="font-medium">Attach trace ({side})</h3>
      <p className="text-muted-foreground">
        User-supplied evidence: attached for this comparison only; the original job is unchanged.
      </p>
      <label className="flex flex-col gap-1">
        <span>{trace ? `Replace ${side} trace file` : `${side} trace file`}</span>
        <input
          type="file"
          accept="application/json,.json"
          className="max-w-full"
          onChange={event => void onFile(event.target)}
        />
      </label>
      <a className="underline" href="/trajectory-trace-example.json" download>
        Download example trace
      </a>
      {problem && <p role="alert">{problem}</p>}
      {trace && (
        <div className="space-y-1">
          <p className="break-all">{trace.name}</p>
          {report?.ok && <p>Attached {report.event_count} events (user-supplied).</p>}
          {report && !report.ok && (
            <div role="alert">
              <p>Trace refused; recorded evidence is shown instead.</p>
              <ul>
                {report.errors.map((error, index) => (
                  <li key={index}>
                    {error.code}: {error.message}
                  </li>
                ))}
              </ul>
            </div>
          )}
          {report?.warnings.map((warning, index) => (
            <p key={index} className="text-muted-foreground">
              {warning.message}
            </p>
          ))}
          <button type="button" className="underline" onClick={onRemove}>
            Remove {side} trace
          </button>
        </div>
      )}
    </section>
  )
}
