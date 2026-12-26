import { useRef, useState } from 'react'
import { Button } from '@readysetcloud/ui'
import type { TrajectoryAnalysis, TrajectoryEvent, TrajectorySide } from '../api'

const SIDES: Array<[TrajectorySide, string]> = [
  ['left', 'Left'],
  ['right', 'Right']
]

function describe(event: TrajectoryEvent | null): string {
  if (!event) return '—'
  return [event.type, event.path ?? event.target, event.status].filter(Boolean).join(' · ')
}

const rowClass =
  'w-full break-all rounded border border-border px-2 py-1 text-left focus-visible:ring-2'

/**
 * Synchronized timeline lanes (#125) with independent scrolling available,
 * jump-to-divergence/failure/retry controls, keyboard-accessible event
 * detail (each row is a button) and a stacked narrow-screen view.
 */
export default function TrajectoryLanes({ lanes }: { lanes: TrajectoryAnalysis['lanes'] }) {
  const [independent, setIndependent] = useState(false)
  const [selected, setSelected] = useState<number | null>(null)
  const buttons = useRef(new Map<number, HTMLButtonElement>())
  const { rows, jumps } = lanes
  const detail = selected === null ? undefined : rows[selected]

  // Focus follows a jump, so keyboard users land on the row and it scrolls into view.
  function jump(index: number) {
    setSelected(index)
    buttons.current.get(index)?.focus()
  }

  function next(targets: number[]) {
    jump(targets.find(index => selected === null || index > selected) ?? targets[0]!)
  }

  const register = (index: number) => (button: HTMLButtonElement | null) => {
    if (button) buttons.current.set(index, button)
  }

  return (
    <section aria-label="Timeline lanes" className="space-y-2 text-sm">
      <h3 className="font-medium">Timeline lanes</h3>
      <p className="text-muted-foreground">{lanes.explanation}</p>
      <p data-testid="trajectory-divergence">
        {jumps.first_divergence === null
          ? 'No divergence in the events shown.'
          : `First divergence at row ${jumps.first_divergence + 1}.`}
      </p>
      <label className="flex items-center gap-2">
        <input
          type="checkbox"
          checked={independent}
          onChange={event => setIndependent(event.target.checked)}
        />
        Independent scrolling
      </label>
      <div className="flex flex-wrap gap-2">
        <Button
          type="button"
          variant="secondary"
          size="sm"
          disabled={jumps.first_divergence === null}
          onClick={() => jump(jumps.first_divergence!)}
        >
          Jump to first divergence
        </Button>
        <Button
          type="button"
          variant="secondary"
          size="sm"
          disabled={jumps.failures.length === 0}
          onClick={() => next(jumps.failures)}
        >
          Jump to next failure
        </Button>
        <Button
          type="button"
          variant="secondary"
          size="sm"
          disabled={jumps.retries.length === 0}
          onClick={() => next(jumps.retries)}
        >
          Jump to next retry
        </Button>
      </div>
      {rows.length === 0 ? (
        <p>No events to show.</p>
      ) : independent ? (
        <div className="grid grid-cols-1 gap-2 md:grid-cols-2">
          {SIDES.map(([side, label]) => (
            <ol
              key={side}
              aria-label={`${label} lane`}
              className="max-h-64 min-w-0 space-y-1 overflow-y-auto"
            >
              {rows.map((row, index) =>
                row[side] ? (
                  <li key={index}>
                    <button
                      type="button"
                      className={rowClass}
                      ref={register(index)}
                      aria-pressed={selected === index}
                      aria-label={`${label} event row ${index + 1}: ${describe(row[side])}`}
                      onClick={() => setSelected(index)}
                    >
                      {describe(row[side])}
                    </button>
                  </li>
                ) : null
              )}
            </ol>
          ))}
        </div>
      ) : (
        <ol className="max-h-96 space-y-1 overflow-y-auto">
          {rows.map((row, index) => (
            <li key={index}>
              <button
                type="button"
                className={`grid grid-cols-1 gap-x-3 md:grid-cols-2 ${rowClass}`}
                ref={register(index)}
                aria-pressed={selected === index}
                aria-label={`Event detail row ${index + 1}: ${row.match}`}
                onClick={() => setSelected(index)}
              >
                {SIDES.map(([side, label]) => (
                  <span key={side}>
                    {label}: {describe(row[side])}
                  </span>
                ))}
              </button>
            </li>
          ))}
        </ol>
      )}
      {detail && (
        <div role="status" data-testid="trajectory-event-detail" className="break-all">
          <p>
            Row {selected! + 1}: {detail.explanation}
          </p>
          {SIDES.map(([side, label]) => {
            const event = detail[side]
            return (
              <p key={side}>
                {label}: {describe(event)}
                {event?.duration_ms !== undefined && ` · ${event.duration_ms} ms`}
                {event?.summary && ` · ${event.summary}`}
              </p>
            )
          })}
        </div>
      )}
      <p className="text-muted-foreground">
        Keyboard: tab to an event and press Enter for detail. Narrow screens stack the lanes.
      </p>
    </section>
  )
}
