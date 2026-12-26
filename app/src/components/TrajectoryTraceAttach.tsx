import { useState } from 'react'
import type { TrajectoryTraceResult } from '../api'

/** The server's limit (`trajectory_trace.MAX_TRACE_BYTES`), checked before reading a file. */
const MAX_TRACE_BYTES = 1_048_576

function readText(file: File): Promise<string> {
  return new Promise((resolve, reject) => {
    const reader = new FileReader()
    reader.onload = () => resolve(String(reader.result))
    reader.onerror = () => reject(reader.error)
    reader.readAsText(file)
  })
}

export interface TrajectoryTraceAttachProps {
  side: 'left' | 'right'
  /** The attached file and the server's verdict on it, when one is attached. */
  attached: { name: string; result: TrajectoryTraceResult } | null
  /** Why the last file chosen was refused; the earlier attachment is kept. */
  problems: string[]
  onAttach: (name: string, text: string) => void
  onRemove: () => void
}

/**
 * Attach a detailed coding trace from the browser (#123). The file stays in
 * the browser for the current comparison and is always labelled user-supplied
 * evidence. Raw arguments, outputs and secrets are omitted by the server-side
 * validator; content is never executed.
 */
export default function TrajectoryTraceAttach({
  side,
  attached,
  problems,
  onAttach,
  onRemove
}: TrajectoryTraceAttachProps) {
  const [localProblem, setLocalProblem] = useState<string | null>(null)

  async function onFile(input: HTMLInputElement) {
    const file = input.files?.[0]
    // Cleared so that choosing the same file again (after fixing it) is a change.
    input.value = ''
    if (!file) return
    setLocalProblem(null)
    if (!file.name.endsWith('.json')) {
      setLocalProblem('Choose a .json trace file.')
    } else if (file.size > MAX_TRACE_BYTES) {
      setLocalProblem('The trace file is larger than 1 MiB.')
    } else {
      onAttach(file.name, await readText(file))
    }
  }

  const shown = localProblem ? [localProblem] : problems
  return (
    <section aria-label={`Attach trace to ${side} attempt`} className="space-y-1 text-sm">
      <h3 className="font-medium">Attach trace ({side})</h3>
      <p className="text-muted-foreground">
        User-supplied evidence: attached for this comparison only; the original job is unchanged.
      </p>
      <label className="flex flex-col gap-1">
        <span>{attached ? 'Replace trace file' : 'Trace file'}</span>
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
      {shown.length > 0 && (
        <div role="alert" className="break-words text-error-600">
          {shown.map(problem => (
            <p key={problem}>{problem}</p>
          ))}
        </div>
      )}
      {attached && (
        <div className="space-y-1">
          <p className="break-all">
            {attached.name}: {attached.result.event_count} events, user-supplied.
          </p>
          {attached.result.warnings.map(warning => (
            <p key={warning.path ?? warning.message} className="text-muted-foreground">
              Warning: {warning.message}
            </p>
          ))}
          <button type="button" className="underline" onClick={onRemove}>
            Remove
          </button>
        </div>
      )}
    </section>
  )
}
