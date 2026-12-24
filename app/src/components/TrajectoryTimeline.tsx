/**
 * TrajectoryTimeline: synchronized lanes for an aligned trajectory pair (#125).
 * Rows come from the server's align_timelines result. Lanes scroll together
 * by default; the toggle lets each lane scroll on its own. Event detail opens
 * from a button, so it works from the keyboard. Narrow screens stack the lanes.
 */

import { useRef, useState } from 'react'

export interface AlignedEvent {
  id?: string | number
  type?: string
  target?: string
  status?: string
  error?: unknown
  [key: string]: unknown
}

export interface AlignedRow {
  left: AlignedEvent | null
  right: AlignedEvent | null
  match: 'matched' | 'left_only' | 'right_only'
  key: [string, string]
  ambiguous: boolean
  explanation: string
}

export interface TrajectoryAlignment {
  rows: AlignedRow[]
  first_divergence_index: number | null
  jumps: { first_divergence: number | null; failures: number[]; retries: number[] }
  summary_only: boolean
  bounded: { truncated: boolean; limit: number; left_total: number; right_total: number }
  explanation: string
}

function Cell({ event, onOpen }: { event: AlignedEvent | null; onOpen: (e: AlignedEvent) => void }) {
  if (!event) return <div className="text-sm text-muted-foreground italic p-1">no event</div>
  return (
    <button
      type="button"
      className="text-left text-sm p-1 w-full rounded hover:bg-muted focus:outline focus:outline-2"
      onClick={() => onOpen(event)}
    >
      {String(event.type ?? event.kind ?? 'event')} {event.target ? String(event.target) : ''}
      {event.status ? ` (${event.status})` : ''}
    </button>
  )
}

export default function TrajectoryTimeline({ alignment }: { alignment: TrajectoryAlignment }) {
  const [independent, setIndependent] = useState(false)
  const [detail, setDetail] = useState<AlignedEvent | null>(null)
  const rowRefs = useRef<Record<number, HTMLElement | null>>({})
  const jump = (index: number | null | undefined) => {
    if (index == null) return
    rowRefs.current[index]?.scrollIntoView?.({ block: 'center' })
    rowRefs.current[index]?.focus()
  }
  const { rows, jumps } = alignment
  const lane = (side: 'left' | 'right', label: string) => (
    <div
      role="list"
      aria-label={`${label} lane`}
      className={independent ? 'max-h-96 overflow-y-auto' : ''}
    >
      {rows.map((row, i) => (
        <div
          key={i}
          role="listitem"
          tabIndex={-1}
          ref={el => {
            if (side === 'left') rowRefs.current[i] = el
          }}
          className={row.match === 'matched' ? 'border-b' : 'border-b bg-muted'}
          title={row.explanation}
        >
          <Cell event={row[side]} onOpen={setDetail} />
          {row.ambiguous && side === 'left' && (
            <span className="text-xs">Ambiguous match: {row.explanation}</span>
          )}
        </div>
      ))}
    </div>
  )
  return (
    <section aria-label="Trajectory timeline" className="space-y-2">
      <p className="text-sm">{alignment.explanation}</p>
      {alignment.bounded.truncated && (
        <p role="status" className="text-sm">
          Showing the first {alignment.bounded.limit} events per lane (left {alignment.bounded.left_total},
          right {alignment.bounded.right_total}).
        </p>
      )}
      <div className="flex flex-wrap gap-2">
        <button type="button" disabled={jumps.first_divergence == null}
          onClick={() => jump(jumps.first_divergence)}>Jump to first divergence</button>
        <button type="button" disabled={!jumps.failures.length}
          onClick={() => jump(jumps.failures[0])}>Jump to first failure</button>
        <button type="button" disabled={!jumps.retries.length}
          onClick={() => jump(jumps.retries[0])}>Jump to first retry</button>
        <label className="text-sm">
          <input type="checkbox" checked={independent}
            onChange={e => setIndependent(e.target.checked)} /> Scroll lanes independently
        </label>
      </div>
      <div className="grid grid-cols-1 md:grid-cols-2 gap-2">
        {lane('left', 'Left')}
        {lane('right', 'Right')}
      </div>
      {detail && (
        <div role="dialog" aria-label="Event detail" className="border p-2 text-sm">
          <pre className="whitespace-pre-wrap">{JSON.stringify(detail, null, 2)}</pre>
          <button type="button" onClick={() => setDetail(null)}>Close</button>
        </div>
      )}
    </section>
  )
}
