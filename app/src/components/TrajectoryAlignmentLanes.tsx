/**
 * Trajectory alignment lanes (#125): render the server's align_timelines
 * result as two lanes. Rows pair comparable actions by normalized
 * type+target; unmatched events keep their lane and their recorded position.
 * Scrolling is synchronized by default and can be switched to independent
 * per-lane scrolling; jump buttons highlight the first divergence, failures
 * and retries; each event is a keyboard-accessible button that expands its
 * full detail; narrow screens stack the two lanes.
 */

import { Fragment, useRef, useState } from 'react'

export interface AlignmentEvent {
  id?: string
  type?: string
  action?: string
  kind?: string
  name?: string
  target?: string
  path?: string
  status?: string
  error?: string
  timestamp?: string
  [key: string]: unknown
}

export interface AlignmentRow {
  left: AlignmentEvent | null
  right: AlignmentEvent | null
  match: 'matched' | 'left_only' | 'right_only'
  key: [string | null, string | null]
  ambiguous: boolean
  explanation: string
}

export interface TimelineAlignment {
  rows: AlignmentRow[]
  first_divergence_index: number | null
  jumps: {
    first_divergence: number | null
    failures: number[]
    retries: number[]
  }
  lanes: {
    left: { total: number; matched: number }
    right: { total: number; matched: number }
  }
  summary_only: boolean
  bounded: {
    truncated: boolean
    limit: number
    left_total: number
    right_total: number
  }
  explanation: string
}

const controlClass =
  'rounded border border-border bg-background px-2 py-1 text-sm disabled:opacity-50'

function eventLabel(event: AlignmentEvent): string {
  const type = event.type ?? event.action ?? event.kind ?? event.name
  const target = event.target ?? event.path
  const label = [type, target].filter(Boolean).join(' · ')
  return label || String(event.id ?? 'event')
}

function EventCell({
  side,
  index,
  event,
  open,
  onToggle
}: {
  side: 'left' | 'right'
  index: number
  event: AlignmentEvent | null
  open: boolean
  onToggle: () => void
}) {
  const detailId = `alignment-detail-${side}-${index}`
  if (!event) {
    return (
      <div
        className="p-1 text-sm text-muted-foreground"
        data-testid={`alignment-empty-${side}-${index}`}
      >
        —
      </div>
    )
  }
  return (
    <div className="space-y-1">
      <button
        type="button"
        aria-expanded={open}
        aria-controls={detailId}
        data-testid={`alignment-event-${side}-${index}`}
        className="rounded border border-border bg-background px-2 py-1 text-left text-sm"
        onClick={onToggle}
      >
        {eventLabel(event)}
        {event.status ? ` (${event.status})` : ''}
      </button>
      {open && (
        <dl
          id={detailId}
          data-testid={detailId}
          className="grid grid-cols-[auto_1fr] gap-x-2 gap-y-1 text-xs"
        >
          {Object.entries(event).map(([field, value]) => (
            <Fragment key={field}>
              <dt className="text-muted-foreground">{field}</dt>
              <dd className="break-all font-mono">
                {typeof value === 'string' ? value : JSON.stringify(value)}
              </dd>
            </Fragment>
          ))}
        </dl>
      )}
    </div>
  )
}

export default function TrajectoryAlignmentLanes({ alignment }: { alignment: TimelineAlignment }) {
  const [independent, setIndependent] = useState(false)
  const [activeRow, setActiveRow] = useState<number | null>(null)
  const [openDetails, setOpenDetails] = useState<Set<string>>(new Set())
  const rowRefs = useRef(new Map<string, HTMLDivElement>())

  const { rows, jumps } = alignment

  function setRef(key: string, el: HTMLDivElement | null) {
    if (el) rowRefs.current.set(key, el)
    else rowRefs.current.delete(key)
  }

  function jumpTo(index: number | null) {
    if (index === null || index < 0 || index >= rows.length) return
    setActiveRow(index)
    // jsdom has no scrollIntoView; guard so tests and old browsers stay safe.
    for (const side of ['left', 'right']) {
      const el = rowRefs.current.get(`${side}:${index}`)
      if (el && typeof el.scrollIntoView === 'function') {
        el.scrollIntoView({ block: 'nearest' })
      }
    }
  }

  function toggleDetail(key: string) {
    setOpenDetails(previous => {
      const next = new Set(previous)
      if (next.has(key)) next.delete(key)
      else next.add(key)
      return next
    })
  }

  function cell(side: 'left' | 'right', index: number, event: AlignmentEvent | null) {
    return (
      <EventCell
        side={side}
        index={index}
        event={event}
        open={openDetails.has(`${side}:${index}`)}
        onToggle={() => toggleDetail(`${side}:${index}`)}
      />
    )
  }

  return (
    <section aria-label="Timeline alignment" className="space-y-3">
      <h3 className="text-sm font-medium">Timeline alignment</h3>
      <p className="text-sm" data-testid="alignment-explanation">
        {alignment.explanation}
      </p>
      <p className="text-xs text-muted-foreground" data-testid="alignment-lanes-summary">
        Left: {alignment.lanes.left.matched}/{alignment.lanes.left.total} matched · Right:{' '}
        {alignment.lanes.right.matched}/{alignment.lanes.right.total} matched
      </p>
      {alignment.summary_only && (
        <p className="text-xs text-muted-foreground" data-testid="alignment-summary-note">
          Step-level view: steps are aligned by kind; no action sequence is inferred from counts.
        </p>
      )}
      {alignment.bounded.truncated && (
        <p className="text-xs text-muted-foreground" data-testid="alignment-bounded-note">
          Lanes bounded to the first {alignment.bounded.limit} events each (true totals:{' '}
          {alignment.bounded.left_total} left, {alignment.bounded.right_total} right).
        </p>
      )}
      <div className="flex flex-wrap gap-2">
        <button
          type="button"
          className={controlClass}
          aria-pressed={independent}
          data-testid="alignment-scroll-toggle"
          onClick={() => setIndependent(value => !value)}
        >
          Independent scrolling
        </button>
        <button
          type="button"
          className={controlClass}
          data-testid="alignment-jump-divergence"
          disabled={jumps.first_divergence === null}
          onClick={() => jumpTo(jumps.first_divergence)}
        >
          First divergence
        </button>
        <button
          type="button"
          className={controlClass}
          data-testid="alignment-jump-failures"
          disabled={jumps.failures.length === 0}
          onClick={() => jumpTo(jumps.failures[0] ?? null)}
        >
          Failures ({jumps.failures.length})
        </button>
        <button
          type="button"
          className={controlClass}
          data-testid="alignment-jump-retries"
          disabled={jumps.retries.length === 0}
          onClick={() => jumpTo(jumps.retries[0] ?? null)}
        >
          Retries ({jumps.retries.length})
        </button>
      </div>
      {independent ? (
        <div className="grid grid-cols-1 gap-2 md:grid-cols-2">
          {(['left', 'right'] as const).map(side => (
            <div
              key={side}
              data-testid={`lane-${side}`}
              className="max-h-96 space-y-1 overflow-y-auto"
            >
              {rows.map((row, index) => {
                const active = activeRow === index
                return (
                  <div
                    key={index}
                    ref={el => setRef(`${side}:${index}`, el)}
                    data-testid={`alignment-cell-${side}-${index}`}
                    data-active={active}
                    aria-current={active ? 'true' : undefined}
                    className={active ? 'rounded bg-muted p-1' : 'p-1'}
                  >
                    {cell(side, index, side === 'left' ? row.left : row.right)}
                  </div>
                )
              })}
            </div>
          ))}
        </div>
      ) : (
        <div data-testid="alignment-lanes" className="max-h-96 space-y-1 overflow-y-auto">
          {rows.map((row, index) => {
            const active = activeRow === index
            const explain = row.match !== 'matched' || row.ambiguous
            return (
              <div
                key={index}
                ref={el => {
                  setRef(`left:${index}`, el)
                  setRef(`right:${index}`, el)
                }}
                data-testid={`alignment-row-${index}`}
                data-active={active}
                aria-current={active ? 'true' : undefined}
                className={`grid grid-cols-1 gap-2 border-b border-border p-1 md:grid-cols-2 ${
                  active ? 'bg-muted' : ''
                }`}
              >
                {cell('left', index, row.left)}
                {cell('right', index, row.right)}
                {explain && (
                  <p
                    className="text-xs text-muted-foreground md:col-span-2"
                    data-testid={`alignment-row-explanation-${index}`}
                  >
                    {row.explanation}
                  </p>
                )}
              </div>
            )
          })}
        </div>
      )}
    </section>
  )
}
