import type { TrajectoryAttachment, TrajectorySide } from '../api'

/** The server refuses a larger trace; checking here avoids reading one at all. */
const MAX_TRACE_BYTES = 1_048_576

export interface TrajectoryTraceAttachProps {
  side: TrajectorySide
  /** The attached file's name, once the server has accepted it. */
  name: string | null
  attachment: TrajectoryAttachment | null
  problems: string[]
  onAttach: (file: File) => void
  onProblem: (message: string) => void
  onRemove: () => void
}

/**
 * Attach a detailed coding trace from the browser (#123). The file stays in
 * the browser for the current comparison, is previewed as validated events,
 * and is always labelled user-supplied evidence. Raw arguments, outputs and
 * secrets are omitted by the server-side validator; content is never executed.
 * A refused file leaves whatever was attached before in place.
 */
export default function TrajectoryTraceAttach({
  side,
  name,
  attachment,
  problems,
  onAttach,
  onProblem,
  onRemove
}: TrajectoryTraceAttachProps) {
  function onFile(input: HTMLInputElement) {
    const file = input.files?.[0]
    // Cleared so that choosing the same (corrected) file again is seen.
    input.value = ''
    if (!file) return
    if (!file.name.endsWith('.json')) onProblem('Choose a .json trace file.')
    else if (file.size > MAX_TRACE_BYTES) onProblem('The trace is larger than 1 MiB.')
    else onAttach(file)
  }

  return (
    <section
      aria-label={`Attach trace to ${side} attempt`}
      className="min-w-0 space-y-2 text-sm"
      data-testid={`trajectory-${side}-attach`}
    >
      <h3 className="font-medium">Attach trace ({side})</h3>
      <p className="text-muted-foreground">
        User-supplied evidence: attached for this comparison only; the original job is unchanged.
      </p>
      <label className="flex flex-col gap-1">
        <span>{name ? 'Replace trace file' : 'Trace file'}</span>
        <input
          type="file"
          accept="application/json,.json"
          className="max-w-full"
          data-testid={`trajectory-${side}-trace`}
          onChange={event => onFile(event.target)}
        />
      </label>
      <a className="underline" href="/trajectory-trace-example.json" download>
        Download example trace
      </a>
      {problems.length > 0 && (
        <ul role="alert" className="text-destructive">
          {problems.map(problem => (
            <li key={problem}>{problem}</li>
          ))}
        </ul>
      )}
      {name && attachment && (
        <div className="space-y-1">
          <p className="break-all">
            {name}: {attachment.events.length} validated events, {attachment.evidence_label}.
          </p>
          {attachment.warnings.map(warning => (
            <p key={warning.path ?? warning.code} className="text-muted-foreground">
              {warning.message}
            </p>
          ))}
          <ol aria-label={`Validated ${side} events`} className="max-h-40 overflow-auto">
            {attachment.events.map(event => (
              <li key={event.id} className="break-all">
                {event.type} {event.path ?? event.target ?? ''} {event.status ?? ''}
              </li>
            ))}
          </ol>
          <button type="button" className="underline" onClick={onRemove}>
            Remove trace
          </button>
        </div>
      )}
    </section>
  )
}
