/**
 * Synchronized two-lane view of a timeline alignment (#125). Renders the rows
 * `align_timelines` produced: matched pairs sit side by side, unmatched
 * events stay on their own lane with a placeholder opposite, and original
 * order is preserved in both lanes. The lanes scroll together unless
 * independent scrolling is toggled on; jump buttons move to the first
 * divergence, the failures and the retries. Every event is a real button, so
 * Tab reaches it, Enter/Space toggles its detail and the arrow keys move
 * between rows; narrow screens stack the lanes.
 */

import { useRef, useState } from 'react'
import type { KeyboardEvent } from 'react'
import type { TrajectoryAlignment, TrajectoryAlignmentRow } from '../api'

export interface TrajectoryAlignmentViewProps {
  alignment: TrajectoryAlignment
}

type Side = 'left' | 'right'

const SIDES: Side[] = ['left', 'right']

function eventField(event: Record<string, unknown>, keys: string[]): unknown {
  for (const key of keys) {
    const value = event[key]
    if (value !== undefined && value !== null) return value
  }
  return undefined
}

function eventLabel(event: Record<string, unknown>): string {
  const type = eventField(event, ['type', 'action', 'kind', 'name'])
  const target = eventField(event, ['target', 'path', 'file', 'file_path'])
  const parts = [type, target].filter(
    (value): value is string => typeof value === 'string' && value.trim().length > 0
  )
  if (parts.length > 0) return parts.join(' ')
  const id = event['id']
  return typeof id === 'string' ? id : 'event'
}

function DetailList({ event }: { event: Record<string, unknown> }) {
  const fields: Array<[string, unknown]> = [
    ['id', event['id']],
    ['type', eventField(event, ['type', 'action', 'kind', 'name'])],
    ['target', eventField(event, ['target', 'path', 'file', 'file_path'])],
    ['status', eventField(event, ['status', 'outcome'])],
    ['timestamp', event['timestamp']],
    ['duration_ms', event['duration_ms']],
    ['error', event['error']]
  ]
  return (
    <dl className="grid grid-cols-[auto_1fr] gap-x-3 gap-y-1 text-xs">
      {fields
        .filter(([, value]) => value !== undefined && value !== null)
        .map(([label, value]) => (
          <div key={label} className="contents">
            <dt className="text-muted-foreground">{label}</dt>
            <dd className="font-mono break-all">
              {typeof value === 'string' ? value : JSON.stringify(value)}
            </dd>
          </div>
        ))}
    </dl>
  )
}

export default function TrajectoryAlignmentView({ alignment }: TrajectoryAlignmentViewProps) {
  const { rows, jumps, lanes, bounded } = alignment
  const [independent, setIndependent] = useState(false)
  const [expanded, setExpanded] = useState<string | null>(null)
  const [currentRow, setCurrentRow] = useState<number | null>(null)
  const laneRefs = useRef<Record<Side, HTMLDivElement | null>>({ left: null, right: null })
  const rowRefs = useRef(new Map<string, HTMLDivElement>())
  const syncing = useRef(false)

  function toggleCell(cellKey: string) {
    setExpanded(current => (current === cellKey ? null : cellKey))
  }

  function handleScroll(side: Side) {
    const source = laneRefs.current[side]
    const target = laneRefs.current[side === 'left' ? 'right' : 'left']
    if (!independent && !syncing.current && source && target) {
      syncing.current = true
      target.scrollTop = source.scrollTop
      syncing.current = false
    }
  }

  function jumpTo(index: number) {
    setCurrentRow(index)
    for (const side of SIDES) {
      const row = rowRefs.current.get(`${side}-${index}`)
      const lane = laneRefs.current[side]
      if (row && lane) {
        lane.scrollTop = row.offsetTop
      }
    }
    const focusTarget =
      rowRefs.current.get(`left-${index}`)?.querySelector('button') ??
      rowRefs.current.get(`right-${index}`)?.querySelector('button')
    focusTarget?.focus()
  }

  function handleCellKeyDown(side: Side, index: number, cellKey: string) {
    return (event: KeyboardEvent<HTMLButtonElement>) => {
      if (event.key === 'Enter' || event.key === ' ') {
        // preventDefault keeps the native button click from double-toggling.
        event.preventDefault()
        toggleCell(cellKey)
        return
      }
      if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
        event.preventDefault()
        const next = event.key === 'ArrowDown' ? index + 1 : index - 1
        if (next >= 0 && next < rows.length) {
          rowRefs.current.get(`${side}-${next}`)?.querySelector('button')?.focus()
        }
      }
    }
  }

  function renderCell(side: Side, index: number, row: TrajectoryAlignmentRow) {
    const event = side === 'left' ? row.left : row.right
    const cellKey = `${side}-${index}`
    const detailId = `alignment-detail-${cellKey}`
    return (
      <div
        key={cellKey}
        ref={element => {
          if (element) rowRefs.current.set(cellKey, element)
        }}
        className="border-b border-border px-2 py-1"
        data-testid={`alignment-row-${cellKey}`}
        aria-current={currentRow === index ? 'true' : undefined}
      >
        {event ? (
          <>
            <button
              type="button"
              className="flex w-full items-center gap-2 text-left text-sm"
              aria-expanded={expanded === cellKey}
              aria-controls={detailId}
              data-testid={`alignment-event-${cellKey}`}
              onClick={() => toggleCell(cellKey)}
              onKeyDown={handleCellKeyDown(side, index, cellKey)}
            >
              <span>{eventLabel(event)}</span>
              {row.match !== 'matched' && (
                <span className="text-xs text-muted-foreground">
                  {row.match === 'left_only' ? 'left only' : 'right only'}
                </span>
              )}
              {row.ambiguous && <span className="text-xs">ambiguous</span>}
            </button>
            <div
              id={detailId}
              data-testid={detailId}
              hidden={expanded !== cellKey}
              className="mt-1 space-y-1 rounded border border-border p-2"
            >
              <DetailList event={event} />
              <p className="text-xs" data-testid={`alignment-explanation-${cellKey}`}>
                {row.explanation}
              </p>
              <p className="text-xs text-muted-foreground" data-testid={`alignment-meta-${cellKey}`}>
                match: {row.match} · key: {JSON.stringify(row.key)}
                {row.ambiguous ? ' · ambiguous: repeated key, paired in occurrence order' : ''}
              </p>
            </div>
          </>
        ) : (
          <span
            className="text-xs text-muted-foreground"
            data-testid={`alignment-empty-${cellKey}`}
          >
            no {side} event
          </span>
        )}
      </div>
    )
  }

  return (
    <section aria-label="Timeline alignment" className="space-y-2">
      <p className="text-xs text-muted-foreground" data-testid="alignment-explanation">
        {alignment.explanation}
      </p>
      {alignment.summary_only && (
        <p className="text-sm" data-testid="alignment-summary-only">
          Step-level view: only summaries exist on at least one side, so steps are aligned by
          kind and no action sequence is inferred from counts.
        </p>
      )}
      {bounded.truncated && (
        <p className="text-sm" data-testid="alignment-bounded">
          Showing the first {bounded.limit} events of each lane ({bounded.left_total} left,{' '}
          {bounded.right_total} right in total).
        </p>
      )}
      <div className="flex flex-wrap items-center gap-2">
        <label className="flex items-center gap-1 text-sm">
          <input
            type="checkbox"
            checked={independent}
            data-testid="alignment-independent-scroll"
            onChange={event => setIndependent(event.target.checked)}
          />
          Independent scrolling
        </label>
        <button
          type="button"
          data-testid="alignment-jump-divergence"
          disabled={jumps.first_divergence === null}
          onClick={() => {
            if (jumps.first_divergence !== null) jumpTo(jumps.first_divergence)
          }}
        >
          First divergence
        </button>
        <button
          type="button"
          data-testid="alignment-jump-failures"
          disabled={jumps.failures.length === 0}
          onClick={() => {
            if (jumps.failures.length > 0) jumpTo(jumps.failures[0])
          }}
        >
          Failures ({jumps.failures.length})
        </button>
        <button
          type="button"
          data-testid="alignment-jump-retries"
          disabled={jumps.retries.length === 0}
          onClick={() => {
            if (jumps.retries.length > 0) jumpTo(jumps.retries[0])
          }}
        >
          Retries ({jumps.retries.length})
        </button>
      </div>
      {rows.length === 0 ? (
        <p data-testid="alignment-empty">No events to align.</p>
      ) : (
        <div className="grid grid-cols-1 gap-2 md:grid-cols-2" data-testid="alignment-lanes">
          {SIDES.map(side => (
            <div key={side} className="flex flex-col gap-1">
              <h3 className="text-sm font-medium" data-testid={`alignment-lane-${side}-summary`}>
                {side === 'left' ? 'Left' : 'Right'} lane: {lanes[side].total} events,{' '}
                {lanes[side].matched} matched
              </h3>
              <div
                ref={element => {
                  laneRefs.current[side] = element
                }}
                role="region"
                aria-label={`${side} lane`}
                data-testid={`alignment-lane-${side}`}
                className="relative max-h-96 overflow-y-auto rounded border border-border"
                onScroll={() => handleScroll(side)}
              >
                {rows.map((row, index) => renderCell(side, index, row))}
              </div>
            </div>
          ))}
        </div>
      )}
    </section>
  )
}
