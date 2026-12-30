/**
 * Two attempts' timelines, aligned (#125): what each did, in the order it did it, with the
 * same action on the same row. The server pairs the events and says why
 * (`nimbus.agentjobs.trajectory_alignment`); this shows the rows and moves between them.
 *
 * Scrolled together the lanes are one list of rows, so a pair cannot drift apart and a narrow
 * screen stacks the two events of each row. Scrolled independently each lane is its own list.
 *
 * The events are one Tab stop, since a long trace would otherwise be hundreds of them: arrow
 * keys move from there. Each opens its own detail in place.
 */

import {
  Fragment,
  memo,
  useCallback,
  useId,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
  type KeyboardEvent
} from 'react'
import { Button, SegmentedControl, StatusBadge, type StatusBadgeTone } from '@readysetcloud/ui'
import type {
  TrajectoryAlignment,
  TrajectoryAlignmentRow,
  TrajectoryEvent,
  TrajectorySide
} from '../api'

export interface TrajectoryTimelineProps {
  alignment: TrajectoryAlignment
  /** What each side's attempt is called. */
  names: Record<TrajectorySide, string>
}

type Scrolling = 'together' | 'apart'

/** Where an event is: its side, and its row. */
interface Place {
  side: TrajectorySide
  at: number
}

/** The rows each side has an event in, in order. */
type Lanes = Record<TrajectorySide, number[]>

const SIDES: TrajectorySide[] = ['left', 'right']
const SIDE_NAMES: Record<TrajectorySide, string> = { left: 'Left', right: 'Right' }
/** Longer targets (a tool's whole input) are cut on the row; the detail has them in full. */
const MAX_TARGET = 160

/** Fields the detail does not list: its place in the attempt, and what it lists apart. */
const UNLISTED = new Set(['index', 'missing_fields'])

const idOf = (side: TrajectorySide, at: number) => `${side}-${at}`
const labelOf = (field: string) => field.replace(/_/g, ' ')

/* -------------------------------------------------------------------------- */
/* One event                                                                  */
/* -------------------------------------------------------------------------- */

function isLong(value: unknown): boolean {
  if (typeof value === 'string') return value.length > 120 || value.includes('\n')
  return typeof value === 'object'
}

function readable(value: unknown): string {
  if (typeof value === 'boolean') return value ? 'yes' : 'no'
  return typeof value === 'object' ? JSON.stringify(value, null, 2) : String(value)
}

/** Everything recorded of the event, and why its row is what it is. */
function EventDetail({
  id,
  event,
  explanation
}: {
  id: string
  event: TrajectoryEvent
  explanation: string
}) {
  // A call without an error is one that worked, not one missing a field.
  const missing = (event.missing_fields ?? []).filter(field => field !== 'error')
  const recorded = Object.entries(event).filter(
    ([field, value]) =>
      value !== null &&
      value !== undefined &&
      !UNLISTED.has(field) &&
      // Most events are not the credited step; only the one that is says so.
      (field !== 'credited' || value === true)
  )
  return (
    <div id={id} className="space-y-2 px-3 py-2 text-xs" data-testid="timeline-detail">
      <p>{explanation}</p>
      <dl className="grid grid-cols-[auto_1fr] gap-x-3 gap-y-1">
        {recorded
          .filter(([, value]) => !isLong(value))
          .map(([field, value]) => (
            <Fragment key={field}>
              <dt className="text-muted-foreground first-letter:uppercase">{labelOf(field)}</dt>
              <dd className="min-w-0 break-words">{readable(value)}</dd>
            </Fragment>
          ))}
      </dl>
      {recorded
        .filter(([, value]) => isLong(value))
        .map(([field, value]) => (
          <div key={field}>
            <p className="mb-1 text-muted-foreground first-letter:uppercase">{labelOf(field)}</p>
            {/* Focusable, so the keyboard can scroll it. */}
            <pre
              role="region"
              aria-label={labelOf(field)}
              tabIndex={0}
              className="max-h-48 overflow-auto rounded bg-muted p-2 font-mono text-foreground"
            >
              {readable(value)}
            </pre>
          </div>
        ))}
      {missing.length > 0 && (
        <p className="text-muted-foreground">Not recorded: {missing.map(labelOf).join(', ')}</p>
      )}
    </div>
  )
}

interface TimelineEventProps extends Place {
  row: TrajectoryAlignmentRow
  event: TrajectoryEvent
  /** Its number in its own lane, from 1. */
  number: number
  isDivergence: boolean
  /** Shares a list with the other side, which a narrow screen stacks under it. */
  stacked: boolean
  open: boolean
  /** The event last jumped or moved to. */
  isCurrent: boolean
  /** The one event Tab lands on. */
  tabbable: boolean
  onToggle: (id: string) => void
}

const TimelineEvent = memo(function TimelineEvent({
  side,
  at,
  row,
  event,
  number,
  isDivergence,
  stacked,
  open,
  isCurrent,
  tabbable,
  onToggle
}: TimelineEventProps) {
  const detailId = useId()
  const alone = row.match !== 'matched'
  const failed = row.failed.includes(side)
  const title = event.type ?? event.action ?? event.name ?? event.kind ?? 'event'
  const target = row.key[1] ?? [event.agent, event.model].filter(Boolean).join(' · ')
  const marks: Array<[StatusBadgeTone, string] | false> = [
    failed && ['error', 'failed'],
    row.retried.includes(side) && ['primary', 'retry'],
    row.ambiguous && ['neutral', 'ambiguous match'],
    alone && ['warning', `${side} only`],
    isDivergence && ['warning', 'first divergence']
  ]
  const tone = failed
    ? 'border-error-300 bg-error-50'
    : alone
      ? 'border-warning-300 bg-warning-50'
      : 'border-border bg-surface'

  // The spaces keep the words of the button's accessible name apart; a flex row drops them.
  return (
    <div className="min-w-0" data-side={side} data-row={at}>
      <button
        type="button"
        aria-expanded={open}
        aria-controls={open ? detailId : undefined}
        aria-current={isCurrent || undefined}
        tabIndex={tabbable ? 0 : -1}
        onClick={() => onToggle(idOf(side, at))}
        // A jump made with the mouse moves focus without a focus ring: this shows where to.
        className={`flex w-full flex-wrap items-center gap-x-2 gap-y-1 rounded border px-2 py-1 text-left text-sm hover:border-primary-400 focus-visible:ring-0 ${tone} ${
          isCurrent ? 'ring-2 ring-ring' : ''
        }`}
      >
        <span className={stacked ? 'text-xs text-secondary-700 md:sr-only' : 'sr-only'}>
          {SIDE_NAMES[side]}
        </span>{' '}
        <span className="text-xs tabular-nums text-secondary-700">{number}</span>{' '}
        <span className="font-medium">{title}</span>{' '}
        {target && (
          <span className="min-w-0 max-w-full truncate font-mono text-xs">
            {target.length > MAX_TARGET ? `${target.slice(0, MAX_TARGET)}…` : target}
          </span>
        )}{' '}
        {marks.map(
          mark =>
            mark && (
              <Fragment key={mark[1]}>
                {/* Not the badge's own role="status": these are hundreds of labels, not news. */}
                <StatusBadge tone={mark[0]} role={undefined}>
                  {mark[1]}
                </StatusBadge>{' '}
              </Fragment>
            )
        )}
      </button>
      {open && <EventDetail id={detailId} event={event} explanation={row.explanation} />}
    </div>
  )
})

/* -------------------------------------------------------------------------- */
/* Moving around                                                              */
/* -------------------------------------------------------------------------- */

/** The lane's event in the row, or the last one before it, or else its first. */
function nearest(lane: number[], at: number): number | undefined {
  return lane.filter(row => row <= at).at(-1) ?? lane[0]
}

/** Where a key moves to from an event; `undefined` when it moves nowhere. */
function destination(key: string, { side, at }: Place, lanes: Lanes): Place | undefined {
  const lane = lanes[side]
  const here = lane.indexOf(at)
  const moves: Record<string, [TrajectorySide, number | undefined]> = {
    ArrowUp: [side, lane[here - 1]],
    ArrowDown: [side, lane[here + 1]],
    Home: [side, lane[0]],
    End: [side, lane.at(-1)],
    ArrowLeft: ['left', side === 'right' ? nearest(lanes.left, at) : undefined],
    ArrowRight: ['right', side === 'left' ? nearest(lanes.right, at) : undefined]
  }
  const [to, row] = moves[key] ?? [side, undefined]
  return row === undefined ? undefined : { side: to, at: row }
}

/** The event an element belongs to: it is its button, or in its open detail. */
function placeOf(element: EventTarget): Place | null {
  const event = (element as HTMLElement).closest<HTMLElement>('[data-row]')
  return event && { side: event.dataset.side as TrajectorySide, at: Number(event.dataset.row) }
}

function findEvent(root: HTMLElement | null, side: TrajectorySide, at: number | undefined) {
  return root?.querySelector<HTMLElement>(`[data-side="${side}"][data-row="${at}"]`) ?? null
}

/**
 * Scrolls the event's row to the top or the middle of its list. Only the list: the page, and
 * the button that was pressed, stay where they are.
 */
function scrollToRow(event: HTMLElement | null, where: 'top' | 'middle') {
  const row = event?.closest('li')
  const list = row?.parentElement
  if (!row || !list?.firstElementChild) return
  const { top, height } = row.getBoundingClientRect()
  const down = top - list.firstElementChild.getBoundingClientRect().top
  list.scrollTop = where === 'top' ? down : down - (list.clientHeight - height) / 2
}

/** The first row in view as the lists are scrolled now: the left's, unless it is empty. */
function rowInView(root: HTMLElement | null): number {
  const events = [...(root?.querySelectorAll<HTMLElement>('[data-row]') ?? [])]
  const bottom = (event: HTMLElement) => event.getBoundingClientRect().bottom
  const top = (event: HTMLElement) => event.closest('ol')?.getBoundingClientRect().top ?? 0
  return Number(events.find(event => bottom(event) > top(event))?.dataset.row ?? 0)
}

/* -------------------------------------------------------------------------- */
/* The timeline                                                               */
/* -------------------------------------------------------------------------- */

const LIST = 'overflow-y-auto rounded-lg border border-border p-2'

export default function TrajectoryTimeline({ alignment, names }: TrajectoryTimelineProps) {
  const { rows, jumps, bounded, comparable, explanation } = alignment
  const [scrolling, setScrolling] = useState<Scrolling>('together')
  const [open, setOpen] = useState<ReadonlySet<string>>(new Set())
  const [current, setCurrent] = useState<Place | null>(null)
  const root = useRef<HTMLDivElement>(null)
  const keep = useRef(0)
  const headingId = useId()
  const hintId = useId()

  const lanes = useMemo<Lanes>(() => {
    const rowsOf = (side: TrajectorySide) => rows.flatMap((row, at) => (row[side] ? [at] : []))
    return { left: rowsOf('left'), right: rowsOf('right') }
  }, [rows])

  const toggle = useCallback((id: string) => {
    setOpen(was => {
      const now = new Set(was)
      if (!now.delete(id)) now.add(id)
      return now
    })
  }, [])

  // Switching makes new lists: they open on the row that was in view, not at the top.
  useLayoutEffect(() => {
    for (const side of SIDES) {
      scrollToRow(findEvent(root.current, side, nearest(lanes[side], keep.current)), 'top')
    }
  }, [scrolling, lanes])

  function focusEvent({ side, at }: Place) {
    findEvent(root.current, side, at)?.querySelector('button')?.focus()
  }

  /** Brings a row to the middle of both lanes and focuses its event; the page stays put. */
  function jump(to: Place) {
    const other = to.side === 'left' ? 'right' : 'left'
    scrollToRow(findEvent(root.current, other, nearest(lanes[other], to.at)), 'middle')
    scrollToRow(findEvent(root.current, to.side, to.at), 'middle')
    focusEvent(to)
  }

  /** The next of these rows after the current event, around again from the last. */
  function jumpToNext(list: number[], sideOf: (row: TrajectoryAlignmentRow) => TrajectorySide) {
    const at = list.find(row => row > (current?.at ?? -1)) ?? list[0]
    jump({ side: sideOf(rows[at]), at })
  }

  function handleKeyDown(event: KeyboardEvent<HTMLDivElement>) {
    if (event.altKey || event.ctrlKey || event.metaKey || event.shiftKey) return
    const from = placeOf(event.target)
    if (!from) return
    if (event.key === 'Escape' && open.has(idOf(from.side, from.at))) {
      toggle(idOf(from.side, from.at))
      focusEvent(from)
      return
    }
    // Inside an open detail the arrows scroll it.
    const to = (event.target as HTMLElement).matches('[data-row] > button')
      ? destination(event.key, from, lanes)
      : undefined
    if (!to) return
    event.preventDefault()
    focusEvent(to)
  }

  // Records that cannot be compared one by one have unmatched rows, but no divergence.
  const divergence = comparable ? jumps.first_divergence : null
  const targets: Array<[string, number[], (row: TrajectoryAlignmentRow) => TrajectorySide]> = [
    [
      'First divergence',
      divergence === null ? [] : [divergence],
      row => (row.left ? 'left' : 'right')
    ],
    [`Next failure (${jumps.failures.length})`, jumps.failures, row => row.failed[0]],
    [`Next retry (${jumps.retries.length})`, jumps.retries, row => row.retried[0]]
  ]

  // Compared again, a run still going may have moved its events to other rows.
  const start: Place = { side: rows[0]?.left ? 'left' : 'right', at: 0 }
  const tabStop = current && rows[current.at]?.[current.side] ? current : start

  function renderEvent(side: TrajectorySide, at: number) {
    const event = rows[at][side]
    const isAt = (place: Place | null) => place?.side === side && place.at === at
    return (
      event && (
        <TimelineEvent
          side={side}
          at={at}
          row={rows[at]}
          event={event}
          number={lanes[side].indexOf(at) + 1}
          isDivergence={at === divergence}
          stacked={scrolling === 'together'}
          open={open.has(idOf(side, at))}
          isCurrent={isAt(current)}
          tabbable={isAt(tabStop)}
          onToggle={toggle}
        />
      )
    )
  }

  /** The end of a list that was cut, so its last row is not read as the attempt's last. */
  function renderCut(sides: TrajectorySide[]) {
    const cut = sides
      .map(side => ({ side, more: bounded[`${side}_total`] - bounded.limit }))
      .filter(({ more }) => more > 0)
    return (
      cut.length > 0 && (
        <li className="p-2 text-center text-xs text-muted-foreground" data-testid="timeline-cut">
          Not shown: {cut.map(({ side, more }) => `${more} more on the ${side}`).join(', ')}.
        </li>
      )
    )
  }

  function renderHeading(side: TrajectorySide, id?: string) {
    const { matched, total } = alignment.lanes[side]
    return (
      <h4 id={id} className="mb-2 text-sm font-medium">
        {SIDE_NAMES[side]}: <span className="break-all">{names[side]}</span>{' '}
        <span className="font-normal text-muted-foreground">
          {matched} of {total} matched
        </span>
      </h4>
    )
  }

  return (
    <section
      aria-labelledby={headingId}
      className="space-y-3 text-sm"
      data-testid="trajectory-timeline"
    >
      <h3 id={headingId} className="text-sm font-semibold">
        Timeline
      </h3>
      <p>{explanation}</p>
      {rows.length > 0 && (
        <>
          <div className="flex flex-wrap items-center justify-between gap-3">
            <div role="group" aria-label="Jump to" className="flex flex-wrap gap-2">
              {targets.map(([label, list, sideOf]) => (
                <Button
                  key={label}
                  variant="secondary"
                  size="sm"
                  disabled={list.length === 0}
                  onClick={() => jumpToNext(list, sideOf)}
                >
                  {label}
                </Button>
              ))}
            </div>
            <SegmentedControl<Scrolling>
              aria-label="Lane scrolling"
              options={[
                { value: 'together', label: 'Scroll together' },
                { value: 'apart', label: 'Scroll independently' }
              ]}
              value={scrolling}
              onChange={value => {
                keep.current = rowInView(root.current)
                setScrolling(value)
              }}
            />
          </div>
          <p id={hintId} className="hidden text-xs text-muted-foreground md:block">
            Arrow keys move between events, Enter opens one, Escape closes it.
          </p>
          <div
            ref={root}
            role="group"
            aria-label="Events"
            aria-describedby={hintId}
            onKeyDown={handleKeyDown}
            onFocus={event => setCurrent(placeOf(event.target))}
          >
            {scrolling === 'together' ? (
              <>
                <div className="grid grid-cols-1 gap-x-4 md:grid-cols-2 md:px-2">
                  {SIDES.map(side => (
                    <Fragment key={side}>{renderHeading(side)}</Fragment>
                  ))}
                </div>
                <ol className={`${LIST} max-h-[32rem]`} data-testid="timeline-rows">
                  {rows.map((row, at) => (
                    <li
                      key={at}
                      className="grid grid-cols-1 gap-x-4 gap-y-1 border-b border-border py-2 last:border-0 md:grid-cols-2 md:border-0 md:py-1"
                      data-match={row.match}
                    >
                      {SIDES.map(side => (
                        <Fragment key={side}>
                          {renderEvent(side, at) ?? (
                            <div
                              aria-hidden="true"
                              className="hidden items-center justify-center rounded border border-dashed border-border text-xs text-muted-foreground md:flex"
                            >
                              No match
                            </div>
                          )}
                        </Fragment>
                      ))}
                    </li>
                  ))}
                  {renderCut(SIDES)}
                </ol>
              </>
            ) : (
              <div className="grid grid-cols-1 gap-4 md:grid-cols-2">
                {SIDES.map(side => (
                  <div key={side} className="min-w-0">
                    {renderHeading(side, `${headingId}-${side}`)}
                    <ol
                      aria-labelledby={`${headingId}-${side}`}
                      className={`${LIST} max-h-72 space-y-2 md:max-h-[32rem]`}
                      data-testid={`timeline-lane-${side}`}
                    >
                      {lanes[side].map(at => (
                        <li key={at}>{renderEvent(side, at)}</li>
                      ))}
                      {lanes[side].length === 0 && (
                        <li className="p-2 text-center text-xs text-muted-foreground">
                          No events.
                        </li>
                      )}
                      {renderCut([side])}
                    </ol>
                  </div>
                ))}
              </div>
            )}
          </div>
        </>
      )}
    </section>
  )
}
