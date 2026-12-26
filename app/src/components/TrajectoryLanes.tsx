import { useRef, useState } from 'react'
import type { TrajectoryEvent, TrajectoryTimeline, TrajectoryTimelineRow } from '../api'

const SIDES = ['left', 'right'] as const
type Side = (typeof SIDES)[number]

function describe(event: TrajectoryEvent): string {
  return [event.type, event.path ?? event.target, event.status].filter(Boolean).join(' · ')
}

function cell(row: TrajectoryTimelineRow, side: Side): string {
  const event = row[side]
  if (!event) return 'no matching event'
  if (side === 'left' ? row.left_filtered_out : row.right_filtered_out) return 'filtered out'
  return describe(event)
}

/** A row stays while either side still has an event the filter keeps. */
function isShown(row: TrajectoryTimelineRow): boolean {
  return SIDES.some(side => row[side] !== null && !row[`${side}_filtered_out`])
}

/**
 * Timeline lanes (#125): aligned rows that scroll together, or two lanes that
 * scroll on their own; jumps to the first divergence, failures and retries;
 * event detail from any row with the keyboard; lanes stack on narrow screens.
 */
export default function TrajectoryLanes({ timeline }: { timeline: TrajectoryTimeline }) {
  const [independent, setIndependent] = useState(false)
  const [selected, setSelected] = useState<number | null>(null)
  const [note, setNote] = useState<string | null>(null)
  const buttons = useRef(new Map<number, HTMLButtonElement>())
  const { rows, jumps } = timeline
  const shown = rows.map((row, index) => ({ row, index })).filter(({ row }) => isShown(row))
  const detail = selected === null ? undefined : rows[selected]

  function jump(index: number) {
    if (!isShown(rows[index])) {
      setNote(`Row ${index + 1} is hidden by the filter.`)
      return
    }
    setNote(null)
    setSelected(index)
    buttons.current.get(index)?.focus()
  }

  /** The next of `targets` after the selected row, wrapping round. */
  function next(targets: number[]) {
    jump(targets.find(index => selected === null || index > selected) ?? targets[0])
  }

  function rowButton(index: number, label: string, children: React.ReactNode, lane: string) {
    return (
      <button
        type="button"
        ref={node => {
          if (node) buttons.current.set(index, node)
          else buttons.current.delete(index)
        }}
        aria-label={label}
        aria-pressed={selected === index}
        data-testid={`trajectory-row-${index}${lane}`}
        className="w-full rounded border border-border p-2 text-left break-words"
        onClick={() => {
          setNote(null)
          setSelected(index)
        }}
      >
        {children}
      </button>
    )
  }

  return (
    <section aria-label="Timeline lanes" className="space-y-2 text-sm">
      <h3 className="font-medium">Timeline lanes</h3>
      <p className="text-muted-foreground">{timeline.explanation}</p>
      <p data-testid="trajectory-divergence">
        {timeline.summary_only
          ? 'Divergence cannot be determined from step summaries.'
          : jumps.first_divergence === null
            ? 'The timelines do not diverge.'
            : `First divergence at row ${jumps.first_divergence + 1}.`}
      </p>
      <div className="flex flex-wrap items-center gap-3">
        <label>
          <input
            type="checkbox"
            checked={independent}
            onChange={event => setIndependent(event.target.checked)}
          />{' '}
          Independent scrolling
        </label>
        <button
          type="button"
          className="underline disabled:opacity-50"
          disabled={jumps.first_divergence === null}
          onClick={() => jump(jumps.first_divergence as number)}
        >
          Jump to first divergence
        </button>
        <button
          type="button"
          className="underline disabled:opacity-50"
          disabled={jumps.failures.length === 0}
          onClick={() => next(jumps.failures)}
        >
          Jump to next failure
        </button>
        <button
          type="button"
          className="underline disabled:opacity-50"
          disabled={jumps.retries.length === 0}
          onClick={() => next(jumps.retries)}
        >
          Jump to next retry
        </button>
      </div>
      {shown.length === 0 && <p>No events to show.</p>}
      {independent ? (
        <div className="grid grid-cols-1 gap-2 md:grid-cols-2">
          {SIDES.map(side => (
            <ol
              key={side}
              aria-label={`${side} lane`}
              className="max-h-80 space-y-1 overflow-y-auto"
            >
              {shown
                .filter(({ row }) => row[side] !== null && !row[`${side}_filtered_out`])
                .map(({ row, index }) => (
                  <li key={index}>
                    {rowButton(
                      index,
                      `Event detail row ${index + 1}, ${side}: ${cell(row, side)}`,
                      `${index + 1}. ${cell(row, side)}`,
                      `-${side}`
                    )}
                  </li>
                ))}
            </ol>
          ))}
        </div>
      ) : (
        <ol className="space-y-1">
          {shown.map(({ row, index }) => (
            <li key={index}>
              {rowButton(
                index,
                `Event detail row ${index + 1}: ${row.match.replace('_', ' ')}`,
                <>
                  <span className="text-muted-foreground">
                    {index + 1}. {row.match.replace('_', ' ')}
                  </span>
                  <span className="grid grid-cols-1 gap-x-3 md:grid-cols-2">
                    <span>Left: {cell(row, 'left')}</span>
                    <span>Right: {cell(row, 'right')}</span>
                  </span>
                </>,
                ''
              )}
            </li>
          ))}
        </ol>
      )}
      {note && <p role="alert">{note}</p>}
      {detail && (
        <div
          role="status"
          data-testid="trajectory-detail"
          className="rounded border border-border p-2 break-words">
          <p>{detail.explanation}</p>
          {SIDES.map(side => {
            const event = detail[side]
            if (!event || detail[`${side}_filtered_out`]) return null
            return (
              <p key={side}>
                {side === 'left' ? 'Left' : 'Right'}: {describe(event)}
                {event.duration_ms !== undefined && ` · ${event.duration_ms} ms`}
                {event.summary && ` · ${event.summary}`}
                {event.error && ` · ${event.error}`}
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
