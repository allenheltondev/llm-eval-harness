import { useRef, useState } from 'react'
import type { TrajectoryAnalysis, TrajectoryEvent, TrajectoryRow } from '../api'

export interface TrajectoryLanesProps {
  alignment: TrajectoryAnalysis['alignment']
  /** Indexes of the rows the filters keep. */
  visibleRows: number[]
}

type Side = 'left' | 'right'

function describe(event: TrajectoryEvent | null): string {
  if (!event) return 'no matching event'
  return [event.type, event.path ?? event.target, event.status].filter(Boolean).join(' · ')
}

function EventDetail({ side, event }: { side: Side; event: TrajectoryEvent | null }) {
  return (
    <p className="break-all">
      {side === 'left' ? 'Left' : 'Right'}: {describe(event)}
      {event?.summary ? `. ${event.summary}` : ''}
      {event?.duration_ms !== undefined ? ` (${event.duration_ms} ms)` : ''}
    </p>
  )
}

const buttonClass = 'rounded border border-border px-2 py-1 disabled:opacity-50'

/**
 * Timeline lanes (#125): aligned rows that scroll together, or each lane on its
 * own; jumps to the first divergence, failures and retries; event detail from
 * the keyboard (every event is a button); lanes stack on narrow screens.
 */
export default function TrajectoryLanes({ alignment, visibleRows }: TrajectoryLanesProps) {
  const [independent, setIndependent] = useState(false)
  const [selected, setSelected] = useState<number | null>(null)
  const container = useRef<HTMLDivElement>(null)

  const { rows, jumps, summary_only: summaryOnly, explanation } = alignment
  const visible = new Set(visibleRows)
  // Summary steps are not actions, so they are never claimed to diverge.
  const divergence = summaryOnly ? null : jumps.first_divergence
  const failures = jumps.failures.filter(index => visible.has(index))
  const retries = jumps.retries.filter(index => visible.has(index))
  const detail = selected !== null && visible.has(selected) ? rows[selected] : undefined

  function jump(index: number) {
    setSelected(index)
    container.current?.querySelector<HTMLElement>(`[data-row="${index}"]`)?.focus()
  }

  /** The next target after the selected row, wrapping around. */
  function next(targets: number[]) {
    const after = targets.find(index => index > (selected ?? -1))
    jump(after ?? targets[0])
  }

  function cell(row: TrajectoryRow, index: number, side: Side) {
    return (
      <button
        key={`${side}-${index}`}
        type="button"
        data-row={index}
        data-testid={`trajectory-${side}-event`}
        aria-pressed={selected === index}
        aria-label={`Event detail row ${index + 1}, ${side}: ${describe(row[side])}`}
        className={`w-full break-all rounded border px-2 py-1 text-left ${
          selected === index ? 'border-primary-600' : 'border-border'
        } ${row[side] ? '' : 'text-muted-foreground'}`}
        onClick={() => setSelected(index)}
      >
        {index + 1}. {describe(row[side])}
      </button>
    )
  }

  const shown = rows.map((row, index) => ({ row, index })).filter(({ index }) => visible.has(index))

  return (
    <section aria-label="Timeline lanes" className="space-y-2 text-sm">
      <h3 className="font-medium">Timeline lanes</h3>
      <p className="text-muted-foreground">{explanation}</p>
      <div className="flex flex-wrap items-center gap-2">
        <label className="flex items-center gap-1">
          <input
            type="checkbox"
            checked={independent}
            onChange={event => setIndependent(event.target.checked)}
          />
          Independent scrolling
        </label>
        <button
          type="button"
          className={buttonClass}
          disabled={divergence === null || !visible.has(divergence)}
          onClick={() => divergence !== null && jump(divergence)}
        >
          Jump to first divergence
        </button>
        <button
          type="button"
          className={buttonClass}
          disabled={failures.length === 0}
          onClick={() => next(failures)}
        >
          Next failure
        </button>
        <button
          type="button"
          className={buttonClass}
          disabled={retries.length === 0}
          onClick={() => next(retries)}
        >
          Next retry
        </button>
      </div>
      <div ref={container}>
        {shown.length === 0 ? (
          <p>No events to show.</p>
        ) : independent ? (
          <div className="grid grid-cols-1 gap-2 md:grid-cols-2">
            {(['left', 'right'] as const).map(side => (
              <div key={side} className="max-h-96 space-y-1 overflow-y-auto">
                {shown
                  .filter(({ row }) => row[side])
                  .map(({ row, index }) => cell(row, index, side))}
              </div>
            ))}
          </div>
        ) : (
          <div className="max-h-96 space-y-2 overflow-y-auto">
            {shown.map(({ row, index }) => (
              <div key={index} className="grid grid-cols-1 gap-1 md:grid-cols-2">
                {cell(row, index, 'left')}
                {cell(row, index, 'right')}
              </div>
            ))}
          </div>
        )}
      </div>
      {detail && (
        <div role="status" data-testid="trajectory-event-detail">
          <p>{detail.explanation}</p>
          <EventDetail side="left" event={detail.left} />
          <EventDetail side="right" event={detail.right} />
        </div>
      )}
      <p className="text-muted-foreground">
        Keyboard: tab to an event and press Enter for detail. Narrow screens stack the lanes.
      </p>
    </section>
  )
}
