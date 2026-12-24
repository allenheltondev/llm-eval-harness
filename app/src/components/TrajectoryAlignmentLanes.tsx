/**
 * Synchronized lanes of two aligned timelines (#125). Rows come from the
 * server's `align_timelines`: matched pairs sit side by side, unmatched
 * events stay on their own lane, and the toolbar jumps to the first
 * divergence, failures and retries. The lanes scroll together unless
 * independent scrolling is toggled on, and stack on narrow screens. Every
 * event is a button whose detail region opens with Enter, Space or click.
 */

import { useRef, useState } from 'react'
import type {
  TrajectoryAlignment,
  TrajectoryAlignmentEvent,
  TrajectoryAlignmentRow
} from '../api'

export interface TrajectoryAlignmentLanesProps {
  alignment: TrajectoryAlignment
}

type Side = 'left' | 'right'
type JumpKind = 'first_divergence' | 'failures' | 'retries'

function eventType(event: TrajectoryAlignmentEvent): string {
  const raw = event.type ?? event.action ?? event.name ?? event.kind
  return raw === undefined || raw === null ? 'event' : String(raw)
}

function eventTarget(event: TrajectoryAlignmentEvent): string | null {
  const raw = event.target ?? event.path
  return raw === undefined || raw === null ? null : String(raw)
}

function matchLabel(row: TrajectoryAlignmentRow): string {
  if (row.match === 'matched') return row.ambiguous ? 'matched · ambiguous' : 'matched'
  return row.match === 'left_only' ? 'left only' : 'right only'
}

export default function TrajectoryAlignmentLanes({ alignment }: TrajectoryAlignmentLanesProps) {
  const [independent, setIndependent] = useState(false)
  const [detail, setDetail] = useState<{ row: number; side: Side } | null>(null)
  const [highlighted, setHighlighted] = useState<number | null>(null)
  const [cursors, setCursors] = useState<Record<string, number>>({})
  const rootRef = useRef<HTMLDivElement>(null)

  const { rows, jumps, lanes, bounded } = alignment

  function toggleDetail(row: number, side: Side) {
    setDetail(current =>
      current && current.row === row && current.side === side ? null : { row, side }
    )
  }

  function jump(kind: JumpKind) {
    const targets =
      kind === 'first_divergence'
        ? jumps.first_divergence === null
          ? []
          : [jumps.first_divergence]
        : jumps[kind]
    if (targets.length === 0) return
    const cursor = cursors[kind] ?? 0
    const target = targets[cursor % targets.length]
    setCursors({ ...cursors, [kind]: cursor + 1 })
    setHighlighted(target)
    const root = rootRef.current
    if (!root) return
    root
      .querySelectorAll<HTMLElement>(`[data-alignment-row="${target}"]`)
      .forEach(element => element.scrollIntoView?.({ block: 'center' }))
    root.querySelector<HTMLElement>(`[data-alignment-row="${target}"] button`)?.focus()
  }

  function renderDetail(row: TrajectoryAlignmentRow, index: number, side: Side) {
    const event = side === 'left' ? row.left : row.right
    const open = detail?.row === index && detail.side === side
    if (!event || !open) return null
    const target = eventTarget(event)
    return (
      <div
        id={`alignment-detail-${index}-${side}`}
        role="region"
        aria-label={`Event detail, row ${index + 1}, ${side} lane`}
        data-testid="alignment-detail"
        className="mt-1 rounded border border-border bg-background p-2 text-xs"
      >
        <dl className="grid grid-cols-[auto_1fr] gap-x-2 gap-y-1">
          <dt className="text-muted-foreground">id</dt>
          <dd>{event.id === undefined ? 'not recorded' : String(event.id)}</dd>
          <dt className="text-muted-foreground">type</dt>
          <dd>{eventType(event)}</dd>
          {target !== null && (
            <>
              <dt className="text-muted-foreground">target</dt>
              <dd className="font-mono">{target}</dd>
            </>
          )}
          {event.status !== undefined && (
            <>
              <dt className="text-muted-foreground">status</dt>
              <dd>{String(event.status)}</dd>
            </>
          )}
          {event.timestamp !== undefined && (
            <>
              <dt className="text-muted-foreground">timestamp</dt>
              <dd>{String(event.timestamp)}</dd>
            </>
          )}
          {event.error ? (
            <>
              <dt className="text-muted-foreground">error</dt>
              <dd>{JSON.stringify(event.error)}</dd>
            </>
          ) : null}
          <dt className="text-muted-foreground">match</dt>
          <dd>{matchLabel(row)}</dd>
          <dt className="text-muted-foreground">key</dt>
          <dd>
            {row.key[0] ?? 'none'} + {row.key[1] ?? 'none'}
          </dd>
          <dt className="text-muted-foreground">why</dt>
          <dd>{row.explanation}</dd>
        </dl>
      </div>
    )
  }

  function renderCell(row: TrajectoryAlignmentRow, index: number, side: Side) {
    const event = side === 'left' ? row.left : row.right
    if (!event) {
      return (
        <div
          className="p-2 text-xs text-muted-foreground"
          data-testid={`alignment-no-event-${index}-${side}`}
        >
          no event
        </div>
      )
    }
    const open = detail?.row === index && detail.side === side
    const target = eventTarget(event)
    return (
      <div className="p-1">
        <button
          type="button"
          data-testid={`alignment-event-${index}-${side}`}
          aria-expanded={open}
          aria-controls={`alignment-detail-${index}-${side}`}
          className="flex w-full flex-wrap items-center gap-2 rounded border border-border px-2 py-1 text-left text-sm hover:bg-muted"
          onClick={() => toggleDetail(index, side)}
          onKeyDown={keyEvent => {
            if (keyEvent.key === 'Enter' || keyEvent.key === ' ') {
              keyEvent.preventDefault()
              toggleDetail(index, side)
            }
          }}
        >
          <span>{eventType(event)}</span>
          {target !== null && <span className="font-mono text-xs">{target}</span>}
          {event.status !== undefined && (
            <span className="text-xs text-muted-foreground">{String(event.status)}</span>
          )}
          {event.error ? <span className="text-xs font-medium">error</span> : null}
        </button>
        {renderDetail(row, index, side)}
      </div>
    )
  }

  function rowAttributes(index: number, row: TrajectoryAlignmentRow) {
    return {
      'data-alignment-row': index,
      'data-match': row.match
    }
  }

  return (
    <section aria-label="Timeline alignment" ref={rootRef} data-testid="alignment-lanes">
      <h3 className="text-sm font-medium">Aligned timelines</h3>
      <div className="flex flex-wrap gap-4 text-sm" data-testid="alignment-lane-totals">
        <span>
          Left: {lanes.left.matched} of {lanes.left.total} matched
          {bounded.truncated ? ` (${bounded.left_total} recorded)` : ''}
        </span>
        <span>
          Right: {lanes.right.matched} of {lanes.right.total} matched
          {bounded.truncated ? ` (${bounded.right_total} recorded)` : ''}
        </span>
      </div>
      <div className="flex flex-wrap items-center gap-2" data-testid="alignment-toolbar">
        <label className="flex items-center gap-1 text-sm">
          <input
            type="checkbox"
            data-testid="alignment-independent-toggle"
            checked={independent}
            onChange={changeEvent => setIndependent(changeEvent.target.checked)}
          />
          Independent scrolling
        </label>
        <button
          type="button"
          data-testid="alignment-jump-divergence"
          disabled={jumps.first_divergence === null}
          onClick={() => jump('first_divergence')}
        >
          First divergence
        </button>
        <button
          type="button"
          data-testid="alignment-jump-failures"
          disabled={jumps.failures.length === 0}
          onClick={() => jump('failures')}
        >
          Failures ({jumps.failures.length})
        </button>
        <button
          type="button"
          data-testid="alignment-jump-retries"
          disabled={jumps.retries.length === 0}
          onClick={() => jump('retries')}
        >
          Retries ({jumps.retries.length})
        </button>
      </div>
      {alignment.summary_only && (
        <p data-testid="alignment-summary-note" className="text-sm">
          Summary-only evidence: steps are aligned by kind, and no action sequence is
          inferred from counts.
        </p>
      )}
      {bounded.truncated && (
        <p data-testid="alignment-bounded-note" className="text-sm">
          Lanes truncated to {bounded.limit} events per side ({bounded.left_total} left,{' '}
          {bounded.right_total} right recorded).
        </p>
      )}
      {rows.length === 0 ? (
        <p data-testid="alignment-empty" className="text-sm text-muted-foreground">
          No events to align.
        </p>
      ) : independent ? (
        <div
          className="grid grid-cols-1 gap-4 md:grid-cols-2"
          data-testid="alignment-independent-lanes"
        >
          {(['left', 'right'] as Side[]).map(side => (
            <section
              key={side}
              aria-label={`${side} lane`}
              data-testid={`alignment-lane-${side}`}
              className="max-h-96 overflow-y-auto"
            >
              {rows.map((row, index) => (
                <div
                  key={index}
                  {...rowAttributes(index, row)}
                  data-testid={`alignment-row-${index}-${side}`}
                  data-highlighted={highlighted === index}
                  className={highlighted === index ? 'rounded bg-muted' : undefined}
                >
                  <p className="px-1 text-xs text-muted-foreground">
                    Row {index + 1} · {matchLabel(row)}
                  </p>
                  {renderCell(row, index, side)}
                </div>
              ))}
            </section>
          ))}
        </div>
      ) : (
        <div data-testid="alignment-shared-scroll" className="max-h-96 overflow-y-auto">
          {rows.map((row, index) => (
            <div
              key={index}
              {...rowAttributes(index, row)}
              data-testid={`alignment-row-${index}`}
              data-highlighted={highlighted === index}
              className={highlighted === index ? 'rounded bg-muted' : undefined}
            >
              <div className="grid grid-cols-1 items-start gap-2 md:grid-cols-[1fr_auto_1fr]">
                {renderCell(row, index, 'left')}
                <p
                  className="px-1 text-xs text-muted-foreground"
                  data-testid={`alignment-match-${index}`}
                >
                  {matchLabel(row)}
                </p>
                {renderCell(row, index, 'right')}
              </div>
            </div>
          ))}
        </div>
      )}
      <p data-testid="alignment-explanation" className="text-xs text-muted-foreground">
        {alignment.explanation}
      </p>
    </section>
  )
}
